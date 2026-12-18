# -*- coding: utf-8 -*-
import json
import logging
import re
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit

from markupsafe import Markup
from odoo import fields, http, _
from odoo.exceptions import UserError
from odoo.http import request
from odoo.tools.mail import html_sanitize
from odoo.addons.bestpay.utils.api_logger import api_call_logger

from ..services.cashea_client import CasheaApiError, CasheaConfigError
from ..services.cashea_payload import normalize_plan_stores

_logger = logging.getLogger(__name__)


class BestPayCasheaController(http.Controller):

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _get_transaction(self, tx_hash):
        if not tx_hash:
            return request.env['payment.transaction'].sudo()
        return request.env['payment.transaction'].sudo().search([
            ('uuid_hash', '=', tx_hash),
            ('provider_id.code', '=', 'cashea'),
        ], limit=1)

    @staticmethod
    def _format_money(value, currency_name='USD'):
        if value in (None, False, ''):
            return ''
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        return f"{currency_name} {number:,.2f}"

    @staticmethod
    def _format_date(value):
        if not value:
            return ''
        text = str(value)
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
            return parsed.strftime('%d/%m/%Y')
        except (ValueError, TypeError):
            return text[:10]

    def _plan_display(self, response):
        stores = normalize_plan_stores(response)
        display = []
        for store in stores:
            initial = None
            regular = []
            for item in store.get('installments') or []:
                if not isinstance(item, dict):
                    continue
                raw_number = (
                    item.get('installmentNumber')
                    if item.get('installmentNumber') is not None
                    else item.get('number')
                )
                try:
                    number = int(raw_number)
                except (TypeError, ValueError):
                    number = None
                entry = {
                    'number': number if number is not None else '',
                    'date': self._format_date(
                        item.get('scheduledPaymentDate')
                        or item.get('date')
                        or ''),
                    'amount_raw': item.get('amount'),
                    'amount': self._format_money(
                        item.get('amount'), 'USD'),
                }
                if number == 0:
                    initial = entry
                else:
                    regular.append(entry)
            if regular:
                amounts = []
                for entry in regular:
                    try:
                        amounts.append(Decimal(str(entry['amount_raw'] or 0)))
                    except Exception:
                        amounts.append(Decimal('0'))
                total = sum(amounts, Decimal('0'))
                rounded = [
                    amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    for amount in amounts
                ]
                difference = (
                    total - sum(rounded, Decimal('0'))
                ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if rounded and difference:
                    rounded[-1] += difference
                for entry, amount in zip(regular, rounded):
                    entry['amount'] = self._format_money(amount, 'USD')
            display.append({
                'store_id': store.get('store_id') or '',
                'initial': initial,
                'installments': regular,
            })
        return display

    def _tx_step(self, tx):
        if tx.state == 'done':
            return 'done'
        if tx.state in ('cancel', 'error', 'no_pagado'):
            return 'unavailable'
        if tx.state in ('draft', 'pending') and tx._bestpay_is_link_expired():
            tx._bestpay_mark_as_unpaid()
            return 'unavailable'
        if tx.cashea_confirmed_at:
            return 'done'
        if tx.cashea_order_id:
            return 'order'
        if tx.cashea_plan_response:
            return 'plan'
        return 'identify'

    def _get_plan_response(self, tx):
        try:
            return json.loads(tx.cashea_plan_response or '[]')
        except (TypeError, ValueError):
            return []

    def _get_return_url(self, tx):
        partner = tx._cashea_get_partner()
        session = tx.bestpay_session_id.sudo()
        candidates = [
            session.return_url_3ro if session else False,
            getattr(partner, 'default_return_url_3ro', False),
        ]
        for candidate in candidates:
            value = (candidate or '').strip()
            if not value:
                continue
            parts = urlsplit(value)
            if parts.scheme.lower() in ('http', 'https') and parts.netloc:
                return value
        return False

    def _render(self, tx, step=None, error=None, unavailable_reason=None):
        partner = tx._cashea_get_partner()
        session = (
            tx.bestpay_session_id.sudo()
            if tx.bestpay_session_id
            else request.env['bestpay.checkout.session'].sudo()
        )
        provider = tx._cashea_get_provider()
        base_url = request.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or ''
        merchant_name = (
            getattr(partner, 'bestpay_checkout_title', False)
            or partner.name
            or 'Comercio'
        )
        merchant_message = (
            getattr(partner, 'bestpay_checkout_message', False) or ''
        )
        logo_url = (
            f"{base_url}/web/image/res.partner/{partner.id}/image_1920"
            if partner.image_1920 else False
        )
        currency_name = tx.currency_id.name if tx.currency_id else 'USD'
        step = step or self._tx_step(tx)
        back_url = False
        if session:
            back_url = (
                f"/pago/bestpay/checkout/{session.uuid_hash}?change=1")
        plan_response = self._get_plan_response(tx)
        values = {
            'tx': tx,
            'session': session,
            'provider': provider,
            'step': step,
            'error': error,
            'unavailable_reason': unavailable_reason or '',
            'merchant_name': merchant_name,
            'merchant_message': Markup(
                html_sanitize(merchant_message or '')),
            'logo_url': logo_url,
            'amount_display': self._format_money(
                tx.amount, currency_name),
            'currency_name': currency_name,
            'reference': tx.external_reference or tx.reference,
            'back_url': back_url,
            'action_base': f"/pago/cashea/checkout/{tx.uuid_hash}",
            'identification': tx.cashea_payer_identification or '',
            'email': tx.cashea_customer_email or '',
            'plan_display': self._plan_display(plan_response),
            'order_id': tx.cashea_order_id or '',
            'cashea_status': tx.cashea_status or '',
            'down_payment_display': self._format_money(
                tx.cashea_down_payment, 'USD'),
            'financed_display': self._format_money(
                tx.cashea_financed_amount, 'USD'),
            'confirmed_at': (
                fields.Datetime.context_timestamp(
                    tx, tx.cashea_confirmed_at).strftime(
                        '%d/%m/%Y %H:%M')
                if tx.cashea_confirmed_at else False
            ),
            'allow_test_down_payment': bool(
                provider.cashea_allow_test_down_payment),
            'return_url': self._get_return_url(tx),
        }
        response = request.render('bestpay_cashea.checkout_form', values)
        response.headers['Cache-Control'] = 'no-store, max-age=0'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        return response

    def _transaction_or_not_found(self, tx_hash):
        return self._get_transaction(tx_hash)

    @staticmethod
    def _valid_email(email):
        return bool(re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email or ''))

    def _store_error(self, tx, error):
        try:
            tx.write({'cashea_last_error': str(error)})
        except Exception:
            _logger.exception(
                "[CASHEA CHECKOUT] No se pudo guardar el último error.")

    def _report_unexpected(self, tx, function_name, error):
        try:
            tx._cashea_report_error(
                function_name,
                'CasheaUnexpectedException',
                str(error),
                is_error=True,
                exc=error,
                dedupe_key='cashea_unexpected:%s' % function_name,
                dedupe_minutes=5,
                http=True,
            )
        except Exception:
            _logger.exception(
                "[CASHEA CHECKOUT] No se pudo reportar el error inesperado "
                "de %s", function_name)

    # ------------------------------------------------------------------
    # Página pública del formulario Cashea (dentro del iframe de BestPay)
    # ------------------------------------------------------------------
    @http.route(
        '/pago/cashea/checkout/<string:tx_hash>',
        type='http', auth='none', methods=['GET'], csrf=False,
    )
    @api_call_logger
    def cashea_checkout_page(self, tx_hash, **kwargs):
        tx = self._transaction_or_not_found(tx_hash)
        if not tx.exists():
            return request.not_found()
        return self._render(tx)

    # ------------------------------------------------------------------
    # Paso 1: simular plan de pagos
    # ------------------------------------------------------------------
    @http.route(
        '/pago/cashea/checkout/<string:tx_hash>/plan',
        type='http', auth='none', methods=['POST'], csrf=False,
    )
    @api_call_logger
    def cashea_simulate_plan(self, tx_hash, **post):
        tx = self._transaction_or_not_found(tx_hash)
        if not tx.exists():
            return request.not_found()
        step = self._tx_step(tx)
        if step in ('done', 'unavailable'):
            return self._render(tx, step=step)
        if tx.cashea_order_id:
            return self._render(tx, step='order')

        identification = re.sub(
            r'\D', '', (post.get('identification_number') or ''))
        email = (post.get('email') or '').strip()
        if len(identification) < 5:
            return self._render(
                tx, step='identify',
                error=_('Ingresa una cédula válida (solo números).'))
        if not self._valid_email(email):
            return self._render(
                tx, step='identify',
                error=_('Ingresa un correo electrónico válido.'))
        try:
            tx.write({
                'cashea_payer_identification': identification,
                'cashea_customer_email': email,
            })
            tx._cashea_simulate_plan(identification)
        except (CasheaApiError, CasheaConfigError, UserError) as error:
            _logger.warning(
                "[CASHEA CHECKOUT] Error simulando plan en %s: %s",
                tx.reference, error)
            self._store_error(tx, error)
            return self._render(
                tx, step='identify', error=str(error))
        except Exception as error:
            _logger.exception(
                "[CASHEA CHECKOUT] Error inesperado simulando plan en %s",
                tx.reference)
            self._report_unexpected(
                tx, 'cashea_simulate_plan', error)
            self._store_error(tx, error)
            return self._render(
                tx, step='identify',
                error=_('Ocurrió un error consultando el plan con Cashea.'))
        return self._render(tx, step='plan')

    # ------------------------------------------------------------------
    # Paso 2: crear orden Cashea
    # ------------------------------------------------------------------
    @http.route(
        '/pago/cashea/checkout/<string:tx_hash>/create',
        type='http', auth='none', methods=['POST'], csrf=False,
    )
    @api_call_logger
    def cashea_create_order(self, tx_hash, **post):
        tx = self._transaction_or_not_found(tx_hash)
        if not tx.exists():
            return request.not_found()
        step = self._tx_step(tx)
        if step in ('done', 'unavailable'):
            return self._render(tx, step=step)
        if tx.cashea_order_id:
            return self._render(tx, step='order')
        identification = tx.cashea_payer_identification or ''
        email = tx.cashea_customer_email or ''
        if not identification or not email:
            return self._render(
                tx, step='identify',
                error=_('Primero confirma tu cédula y correo electrónico.'))
        try:
            tx._cashea_create_order(identification, email)
        except (CasheaApiError, CasheaConfigError, UserError) as error:
            _logger.warning(
                "[CASHEA CHECKOUT] Error creando orden en %s: %s",
                tx.reference, error)
            self._store_error(tx, error)
            return self._render(tx, step='plan', error=str(error))
        except Exception as error:
            _logger.exception(
                "[CASHEA CHECKOUT] Error inesperado creando orden en %s",
                tx.reference)
            self._report_unexpected(
                tx, 'cashea_create_order', error)
            self._store_error(tx, error)
            return self._render(
                tx, step='plan',
                error=_('Ocurrió un error creando la orden en Cashea.'))
        return self._render(tx, step='order')

    # ------------------------------------------------------------------
    # Paso 3: refrescar o confirmar inicial (modo prueba)
    # ------------------------------------------------------------------
    @http.route(
        '/pago/cashea/checkout/<string:tx_hash>/refresh',
        type='http', auth='none', methods=['POST'], csrf=False,
    )
    @api_call_logger
    def cashea_refresh_order(self, tx_hash, **post):
        tx = self._transaction_or_not_found(tx_hash)
        if not tx.exists():
            return request.not_found()
        step = self._tx_step(tx)
        if step in ('done', 'unavailable'):
            return self._render(tx, step=step)
        if not tx.cashea_order_id:
            return self._render(tx, step='identify')
        try:
            tx._cashea_get_fresh_order()
        except (CasheaApiError, CasheaConfigError, UserError) as error:
            self._store_error(tx, error)
            return self._render(tx, step='order', error=str(error))
        except Exception as error:
            _logger.exception(
                "[CASHEA CHECKOUT] Error inesperado actualizando orden en %s",
                tx.reference)
            self._report_unexpected(
                tx, 'cashea_refresh_order', error)
            self._store_error(tx, error)
            return self._render(
                tx, step='order',
                error=_('Ocurrió un error actualizando la orden en Cashea.'))
        return self._render(tx, step='order')

    @http.route(
        '/pago/cashea/checkout/<string:tx_hash>/confirm',
        type='http', auth='none', methods=['POST'], csrf=False,
    )
    @api_call_logger
    def cashea_confirm_down_payment(self, tx_hash, **post):
        tx = self._transaction_or_not_found(tx_hash)
        if not tx.exists():
            return request.not_found()
        step = self._tx_step(tx)
        if step == 'done':
            return self._render(tx, step='done')
        if step == 'unavailable':
            return self._render(tx, step='unavailable')
        if not tx.cashea_order_id:
            return self._render(
                tx, step='identify',
                error=_('Primero debes crear la orden Cashea.'))
        try:
            tx._cashea_confirm_down_payment()
        except (CasheaApiError, CasheaConfigError, UserError) as error:
            _logger.warning(
                "[CASHEA CHECKOUT] Error confirmando inicial en %s: %s",
                tx.reference, error)
            self._store_error(tx, error)
            return self._render(tx, step='order', error=str(error))
        except Exception as error:
            _logger.exception(
                "[CASHEA CHECKOUT] Error inesperado confirmando inicial en %s",
                tx.reference)
            self._report_unexpected(
                tx, 'cashea_confirm_down_payment', error)
            self._store_error(tx, error)
            return self._render(
                tx, step='order',
                error=_('Ocurrió un error confirmando el pago inicial.'))
        return self._render(tx, step='done')
