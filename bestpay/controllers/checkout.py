# -*- coding: utf-8 -*-
import json
import logging
import re
from urllib.parse import urlsplit

import werkzeug
from markupsafe import Markup

from odoo import fields, http, _
from odoo.exceptions import UserError
from odoo.http import request
from odoo.tools.mail import html_sanitize

from ..services.checkout_service import BestPayCheckoutService
from ..utils.business_logger import log_business_error

_logger = logging.getLogger(__name__)


class BestPayCheckoutController(http.Controller):

    # =========================================================================
    # UTILIDADES
    # =========================================================================
    def _bestpay_get_session(self, session_hash):
        if not session_hash:
            return request.env['bestpay.checkout.session'].sudo()
        return request.env['bestpay.checkout.session'].sudo().search(
            [('uuid_hash', '=', session_hash)], limit=1)

    @staticmethod
    def _bestpay_is_absolute_http_url(value):
        if not value:
            return False
        parts = urlsplit(str(value).strip())
        return parts.scheme.lower() in ('http', 'https') and bool(parts.netloc)

    @staticmethod
    def _bestpay_format_ve_number(value, decimals=2):
        """Formatea un número al estilo venezolano: 1.234,56."""
        if value in (None, False, ''):
            return ''
        text = f"{float(value):,.{decimals}f}"
        return text.replace(',', 'X').replace('.', ',').replace('X', '.')

    @staticmethod
    def _bestpay_format_money(amount, currency):
        if not amount or not currency:
            return ''
        symbol = currency.symbol or currency.name
        return f"{symbol} {BestPayCheckoutController._bestpay_format_ve_number(amount)}"

    def _bestpay_checkout_values(self, session, page_state,
                                 methods=None, error=None, iframe_url=None,
                                 frame_height=880):
        partner = session.bestpay_client_id.sudo()
        base_url = request.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or ''
        merchant_name = (
            getattr(partner, 'bestpay_checkout_title', False)
            or partner.name
        )
        merchant_message = (
            getattr(partner, 'bestpay_checkout_message', False) or ''
        )
        primary_color = (
            getattr(partner, 'bestpay_checkout_primary_color', False)
            or '#0033a0'
        )
        if not re.fullmatch(r'#[0-9a-fA-F]{3,8}', primary_color or ''):
            primary_color = '#0033a0'
        logo_url = (
            f"{base_url}/web/image/res.partner/{partner.id}/image_1920"
            if partner.image_1920 else False
        )
        session_return_url = (session.return_url_3ro or '').strip()
        if session_return_url and not self._bestpay_is_absolute_http_url(
                session_return_url):
            # Una URL relativa se resolvería contra el host de BestPay y
            # enviaría al pagador a BestPay en vez del comercio.
            _logger.warning(
                "[BESTPAY CHECKOUT] URL de retorno relativa ignorada en la "
                "sesión %s: %s", session.name, session_return_url,
            )
            session_return_url = ''
        partner_return_url = (
            getattr(partner, 'default_return_url_3ro', False) or ''
        ).strip()
        if partner_return_url and not self._bestpay_is_absolute_http_url(
                partner_return_url):
            partner_return_url = ''
        return_url = session_return_url or partner_return_url or False
        selected_method = session.selected_method_id
        selected_method_label = False
        if selected_method:
            selected_method_label = (
                selected_method.bestpay_selector_label
                or selected_method.name
            )
        expires_display = False
        if session.expires_at:
            expires_display = fields.Datetime.context_timestamp(
                session, session.expires_at).strftime('%d/%m/%Y %H:%M')
        return {
            'session': session,
            'page_state': page_state,
            'merchant_name': merchant_name,
            'merchant_message': Markup(
                html_sanitize(merchant_message or '')),
            'primary_color': primary_color,
            'logo_url': logo_url,
            'return_url': return_url,
            'amount_display': self._bestpay_format_money(
                session.amount, session.currency_id),
            'amount_ves_display': (
                self._bestpay_format_money(
                    session.amount_ves, session.currency_ves_id)
                if session.amount_ves
                and session.currency_id.name != 'VES' else False
            ),
            'rate_display': (
                self._bestpay_format_ve_number(session.exchange_rate_bcv)
                if session.exchange_rate_bcv else False
            ),
            'reference': session.external_reference,
            'expires_display': expires_display,
            'selected_method_label': selected_method_label,
            'methods': methods if methods is not None else [],
            'error': error,
            'iframe_url': iframe_url,
            'frame_height': frame_height,
            'change_url': (
                f"/pago/bestpay/checkout/{session.uuid_hash}?change=1"
            ),
        }

    def _bestpay_render_page(self, template, session, page_state,
                             methods=None, error=None, iframe_url=None,
                             frame_height=880):
        response = request.render(
            template,
            self._bestpay_checkout_values(
                session, page_state, methods=methods, error=error,
                iframe_url=iframe_url, frame_height=frame_height),
        )
        response.headers['Cache-Control'] = 'no-store, max-age=0'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        # El hash de la sesión no debe viajar en el Referer hacia los CDN.
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        return response

    # =========================================================================
    # PÁGINA PÚBLICA DEL SELECTOR
    # =========================================================================
    @http.route(
        '/pago/bestpay/checkout/<string:session_hash>',
        type='http', auth='none', methods=['GET'], csrf=False,
    )
    def checkout_page(self, session_hash, **kwargs):
        session = self._bestpay_get_session(session_hash)
        if not session.exists():
            return request.not_found()

        # Link vencido: se sincroniza el estado antes de renderizar.
        if session.state in ('open', 'in_progress') and \
                session._bestpay_is_expired():
            session._bestpay_mark_expired()

        if session.state == 'paid':
            return self._bestpay_render_page(
                'bestpay.checkout_result', session, 'paid')
        if session.state in ('expired', 'cancelled', 'superseded'):
            return self._bestpay_render_page(
                'bestpay.checkout_result', session, session.state)

        change = str(kwargs.get('change') or '').strip().lower() in (
            '1', 'true', 'yes', 'si', 'sí',
        )

        if session.state == 'in_progress' and not change:
            transaction = session.selected_transaction_id
            if transaction and transaction.state == 'done':
                session._bestpay_mark_paid(transaction)
                return self._bestpay_render_page(
                    'bestpay.checkout_result', session, 'paid')

            if transaction and transaction.state in ('draft', 'pending'):
                display = (
                    session.selected_method_id.bestpay_checkout_display
                    or 'redirect'
                )
                payment_url = transaction._bestpay_get_checkout_url()
                if display == 'iframe' and payment_url:
                    return self._bestpay_render_page(
                        'bestpay.checkout_embedded', session, 'in_progress',
                        iframe_url=payment_url)
                if payment_url:
                    return werkzeug.utils.redirect(payment_url, code=303)
                return self._bestpay_render_page(
                    'bestpay.checkout_selector', session, 'in_progress',
                    methods=session._bestpay_get_methods(),
                    error=_(
                        'No se pudo cargar el formulario del método '
                        'elegido. Elige otro método.'),
                )

            if transaction and transaction.state in (
                    'cancel', 'error', 'no_pagado'):
                return self._bestpay_render_page(
                    'bestpay.checkout_selector', session, 'in_progress',
                    methods=session._bestpay_get_methods(),
                    error=_(
                        'El intento anterior ya no está disponible. Elige '
                        'otro método de pago.'),
                )

        session._bestpay_recalculate_amounts()
        return self._bestpay_render_page(
            'bestpay.checkout_selector', session, session.state,
            methods=session._bestpay_get_methods(),
        )

    @http.route(
        '/pago/bestpay/checkout/<string:session_hash>/select',
        type='http', auth='none', methods=['POST'], csrf=False,
    )
    def checkout_select_method(self, session_hash, **post):
        session = self._bestpay_get_session(session_hash)
        if not session.exists():
            return request.not_found()

        if session.state == 'paid':
            return self._bestpay_render_page(
                'bestpay.checkout_result', session, 'paid')
        if session.state in ('expired', 'cancelled', 'superseded'):
            return self._bestpay_render_page(
                'bestpay.checkout_result', session, session.state)
        if session._bestpay_is_expired():
            session._bestpay_mark_expired()
            return self._bestpay_render_page(
                'bestpay.checkout_result', session, 'expired')

        method_key = (post.get('method_key') or '').strip()
        try:
            service = BestPayCheckoutService(request.env)
            _transaction, payment_link = service.select_method(
                session, method_key)
            if not payment_link:
                raise UserError(_(
                    'No se pudo generar el link de pago para el método '
                    'elegido.'))

            display = (
                session.selected_method_id.bestpay_checkout_display
                or 'redirect'
            )
            if display == 'iframe':
                # El formulario se muestra dentro de la misma página de
                # BestPay; la URL no cambia.
                return werkzeug.utils.redirect(session.checkout_url, code=303)
            return werkzeug.utils.redirect(payment_link, code=303)
        except UserError as error:
            if session.state in (
                    'paid', 'expired', 'cancelled', 'superseded'):
                return self._bestpay_render_page(
                    'bestpay.checkout_result', session, session.state,
                    error=str(error))
            page_state = (
                session.state if session.state in ('open', 'in_progress')
                else 'open'
            )
            return self._bestpay_render_page(
                'bestpay.checkout_selector', session, page_state,
                methods=session._bestpay_get_methods(),
                error=str(error),
            )
        except Exception as error:
            _logger.exception(
                "[BESTPAY CHECKOUT] Error seleccionando método en %s: %s",
                session.name, error,
            )
            try:
                log_business_error(
                    request.env,
                    'checkout_select_method',
                    input_data={
                        'session': session.name,
                        'method_key': method_key,
                    },
                    output_data=(
                        'Error seleccionando método de pago: %s' % error),
                    exc=error,
                    is_error=True,
                    http=True,
                    meta={'session': session.name},
                )
            except Exception:
                _logger.exception(
                    '[BESTPAY CHECKOUT] No se pudo registrar el error.')
            page_state = (
                session.state if session.state in ('open', 'in_progress')
                else 'open'
            )
            return self._bestpay_render_page(
                'bestpay.checkout_selector', session, page_state,
                methods=session._bestpay_get_methods(),
                error=_(
                    'Ocurrió un error al iniciar el pago. Intenta '
                    'nuevamente.'),
            )

    @http.route(
        '/pago/bestpay/checkout/<string:session_hash>/status',
        type='http', auth='none', methods=['GET'], csrf=False,
    )
    def checkout_status(self, session_hash, **kwargs):
        session = self._bestpay_get_session(session_hash)
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'Cache-Control': 'no-store, max-age=0',
        }
        if not session.exists():
            return request.make_response(
                json.dumps({'status': 'not_found'}), status=404,
                headers=headers)
        paid_tx = session.selected_transaction_id
        data = {
            'status': session.state,
            'paid': session.state == 'paid',
            'external_reference': session.external_reference,
            'selected_method_key': session.selected_method_key or False,
            'transaction_status': paid_tx.state if paid_tx else False,
            'redirect_url': session.return_url_3ro or False,
        }
        return request.make_response(
            json.dumps(data), status=200, headers=headers)
