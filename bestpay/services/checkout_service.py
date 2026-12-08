# -*- coding: utf-8 -*-
import json
import logging
from datetime import datetime, timedelta, timezone

from odoo import fields, _
from odoo.exceptions import UserError

from ..utils.identity import extract_payer_identity

_logger = logging.getLogger(__name__)


class BestPayCheckoutService(object):
    """Orquesta el link de pago con selección de método.

    El servicio es agnóstico al banco: solo resuelve la clave
    ``proveedor:método`` y delega el link final en
    ``payment.transaction._bestpay_process_transaction_with_bank``.
    """

    def __init__(self, env):
        self.env = env

    # =========================================================================
    # CATÁLOGO DE MÉTODOS
    # =========================================================================
    def get_available_methods(self, partner, include_hidden=False,
                              only_hosted=False):
        partner = partner.sudo()
        providers = partner.allowed_provider_ids.filtered(
            lambda provider: (
                provider.is_bestpay_provider
                and provider.state != 'disabled'
            )
        )
        methods = []
        for provider in providers:
            provider_methods = provider.payment_method_ids.filtered(
                lambda method: method.active)
            for method in provider_methods:
                mode = method.bestpay_selector_mode or 'hidden'
                if mode == 'hidden' and not include_hidden:
                    continue
                if only_hosted and mode != 'hosted':
                    continue
                methods.append({
                    'key': f"{provider.code}:{method.code}",
                    'provider_code': provider.code,
                    'provider_name': provider.name,
                    'method_code': method.code,
                    'name': method.bestpay_selector_label or method.name,
                    'description': method.bestpay_selector_description or '',
                    'icon': method.bestpay_selector_icon or 'fa-credit-card',
                    'badge': method.bestpay_selector_badge or '',
                    'mode': mode,
                    'flow_type': method.bestpay_selector_flow or 'redirect',
                    'display': method.bestpay_checkout_display or 'redirect',
                    'sequence': (
                        method.bestpay_selector_sequence
                        or method.sequence or 10
                    ),
                })
        methods.sort(key=lambda item: (item['sequence'], item['name']))
        return methods

    def get_method(self, method_key):
        if not method_key or ':' not in method_key:
            raise UserError(_('Método de pago inválido.'))
        provider_code, method_code = method_key.split(':', 1)
        provider = self.env['payment.provider'].sudo().search([
            ('code', '=', provider_code),
            ('is_bestpay_provider', '=', True),
            ('state', '!=', 'disabled'),
        ], limit=1)
        if not provider:
            raise UserError(_('El proveedor de pago no está disponible.'))
        method = self.env['payment.method'].sudo().search([
            ('code', '=', method_code),
            ('provider_ids', 'in', provider.id),
            ('active', '=', True),
        ], limit=1)
        if not method:
            raise UserError(_('El método de pago no está disponible.'))
        return provider, method

    # =========================================================================
    # ORDEN / SESIÓN
    # =========================================================================
    def prepare_order_amounts(self, amount, currency_code):
        """Normaliza monto/moneda igual que el endpoint create histórico."""
        try:
            amount_float = float(amount)
        except (TypeError, ValueError):
            raise UserError(_('El formato del campo "amount" es inválido.'))
        if amount_float <= 0:
            raise UserError(_('El monto debe ser un valor mayor a cero.'))

        currency = self.env['res.currency'].sudo().search(
            [('name', '=', str(currency_code).upper())], limit=1)
        if not currency:
            raise UserError(
                _('La moneda "%s" no existe.') % currency_code)

        rate = self.env['payment.transaction'].sudo().new(
            {})._get_bcv_rate_or_fetch()
        currency_usd = self.env['res.currency'].sudo().search(
            [('name', '=', 'USD')], limit=1)

        code = str(currency_code).upper()
        if code == 'VES':
            amount_odoo = round(amount_float / rate, 2)
            amount_ves = amount_float
            currency_final = currency_usd
            is_recalculable = False
            exchange_rate = rate
        elif code == 'USD':
            amount_odoo = amount_float
            amount_ves = round(amount_float * rate, 2)
            currency_final = currency_usd
            is_recalculable = True
            exchange_rate = rate
        elif code == 'EUR':
            latest_rate_eur = self.env['res.currency.rate'].sudo().search(
                [('currency_id', '=', currency.id)],
                order='name desc', limit=1)
            rate_eur_usd = latest_rate_eur.rate if latest_rate_eur else 1.0
            amount_usd = round(amount_float / rate_eur_usd, 2)
            amount_ves = round(amount_usd * rate, 2)
            amount_odoo = amount_float
            currency_final = currency
            is_recalculable = True
            exchange_rate = round(amount_ves / amount_float, 4)
        else:
            raise UserError(
                _('La moneda "%s" no está soportada.') % currency_code)

        return {
            'original_amount': amount_float,
            'original_currency': currency,
            'amount_odoo': amount_odoo,
            'amount_ves': amount_ves,
            'currency': currency_final,
            'exchange_rate': exchange_rate,
            'is_recalculable': is_recalculable,
        }

    def create_session(self, partner, data):
        partner = partner.sudo()
        if not partner.bestpay_selector_enabled:
            raise UserError(_(
                'El selector de métodos de pago no está habilitado para '
                'este cliente.'))

        payer_phone, _payer_document = extract_payer_identity(data)

        amount = data.get('amount')
        currency_code = data.get('currency')
        external_reference = (data.get('external_reference') or '').strip()
        if not amount or not currency_code or not external_reference:
            raise UserError(_(
                'Faltan campos obligatorios: amount, currency y '
                'external_reference.'))

        prepared = self.prepare_order_amounts(amount, currency_code)
        available = self.get_available_methods(partner, only_hosted=True)
        available_by_key = {method['key']: method for method in available}

        requested = (
            data.get('allowed_methods')
            or data.get('allowed_method_keys')
        )
        if requested:
            if isinstance(requested, str):
                try:
                    requested = json.loads(requested)
                except (TypeError, ValueError):
                    requested = [requested]
            if not isinstance(requested, (list, tuple)):
                raise UserError(_(
                    'allowed_methods debe ser una lista de claves '
                    '"proveedor:método".'))
            keys = [str(key).strip() for key in requested if str(key).strip()]
            invalid = [key for key in keys if key not in available_by_key]
            if invalid:
                raise UserError(_(
                    'Estos métodos no están disponibles para el cliente: %s')
                    % ', '.join(invalid))
            requested_provider = (data.get('provider') or '').strip()
            if requested_provider:
                keys = [
                    key for key in keys
                    if available_by_key[key]['provider_code']
                    == requested_provider
                ]
        else:
            requested_provider = (data.get('provider') or '').strip()
            if requested_provider:
                keys = [
                    method['key'] for method in available
                    if method['provider_code'] == requested_provider
                ]
            else:
                keys = list(available_by_key.keys())

        if not keys:
            raise UserError(_(
                'No hay métodos de pago con selector habilitados para '
                'este cliente.'))

        Session = self.env['bestpay.checkout.session'].sudo()
        domain = [
            ('bestpay_client_id', '=', partner.id),
            ('external_reference', '=', external_reference),
        ]

        # Idempotencia: misma orden, mismo monto y mismos métodos reutilizan
        # el link vigente. Un cambio de monto invalida el link anterior.
        existing = Session.search(
            domain + [('state', 'in', ('open', 'in_progress'))],
            order='create_date desc, id desc', limit=1)
        if existing and existing._bestpay_is_expired():
            # Si el cron todavía no la marcó, se cierra aquí para que el
            # comercio reciba un link nuevo y no uno vencido.
            existing._bestpay_mark_expired()
            existing = Session
        if existing:
            same_amount = abs(
                (existing.amount or 0.0)
                - prepared['original_amount']) <= 0.01
            same_currency = (
                existing.currency_id.id
                == prepared['original_currency'].id
            )
            same_keys = sorted(existing._bestpay_get_method_keys()) == sorted(
                keys)
            if same_amount and same_currency and same_keys:
                existing._bestpay_recalculate_amounts()
                # Si la sesión se creó antes de esta mejora, se completa la
                # identidad del pagador sin pisar un valor ya existente.
                identity_updates = {}
                if payer_phone and not existing.customer_phone:
                    identity_updates['customer_phone'] = payer_phone
                if identity_updates:
                    existing.write(identity_updates)
                return existing

            # No reemplazar un link mientras el banco está cobrando por C2P:
            # el pagador podría terminar pagando el link viejo y el nuevo.
            processing_c2p = existing.transaction_ids.filtered(
                lambda tx: (
                    getattr(tx.payment_method_id, 'code', '') == 'bdv_c2p'
                    and getattr(tx, 'bdv_c2p_status', False) == 'processing'
                ))
            if processing_c2p:
                raise UserError(_(
                    'Hay un cobro C2P en proceso para esta orden. Espera el '
                    'resultado antes de generar un nuevo link de pago.'))
            existing._bestpay_mark_superseded()

        paid = Session.search(
            domain + [('state', '=', 'paid')],
            order='create_date desc, id desc', limit=1)
        if paid:
            return paid

        session = Session.create({
            'bestpay_client_id': partner.id,
            'external_reference': external_reference,
            'amount': prepared['original_amount'],
            'currency_id': prepared['original_currency'].id,
            'transaction_amount': prepared['amount_odoo'],
            'transaction_currency_id': prepared['currency'].id,
            'amount_ves': prepared['amount_ves'],
            'exchange_rate_bcv': prepared['exchange_rate'],
            'is_recalculable_ves': prepared['is_recalculable'],
            'return_url_3ro': (
                (data.get('return_url_3ro') or '').strip() or False),
            'client_note': data.get('note') or data.get('client_note') or False,
            'customer_phone': payer_phone or False,
            'allowed_method_keys': json.dumps(keys, ensure_ascii=False),
            'expires_at': fields.Datetime.now() + timedelta(
                hours=Session.BESTPAY_SESSION_EXPIRATION_HOURS),
            'metadata': json.dumps({
                key: value for key, value in data.items()
                if key not in (
                    'amount', 'currency', 'external_reference',
                    'note', 'client_note', 'return_url_3ro',
                    'customer_phone',
                )
            }, ensure_ascii=False, default=str),
            'company_id': self.env.company.id,
        })
        session._bestpay_set_name()
        _logger.info(
            "[BESTPAY CHECKOUT] Sesión %s creada para %s / %s.",
            session.name, partner.name, external_reference,
        )
        return session

    def serialize_session(self, session):
        session.ensure_one()
        methods = session._bestpay_get_methods()
        payment_link = session.checkout_url
        if session.state == 'paid' and session.selected_transaction_id:
            # Para una orden ya pagada, el comercio recibe directamente la
            # pantalla de resultado del intento ganador, no un selector nuevo.
            payment_link = (
                session.selected_transaction_id._bestpay_get_checkout_url()
                or payment_link
            )
        return {
            'status': 'success',
            'message': (
                'Esta orden ya fue pagada.'
                if session.state == 'paid'
                else 'Link de pago creado correctamente.'
            ),
            'session_id': session.id,
            'uuid_hash': session.uuid_hash,
            'external_reference': session.external_reference,
            'transaction_status': session.state,
            'payment_link': payment_link,
            'checkout_url': payment_link,
            'expires_at': fields.Datetime.to_string(session.expires_at),
            'amount': session.amount,
            'currency': session.currency_id.name,
            'amount_ves': session.amount_ves,
            'exchange_rate': session.exchange_rate_bcv,
            'methods': methods,
        }

    # =========================================================================
    # SELECCIÓN Y TRANSACCIÓN
    # =========================================================================
    def select_method(self, session, method_key):
        session = session.sudo()
        if not session.exists():
            raise UserError(_('La sesión de pago no existe.'))
        if session.state == 'paid':
            raise UserError(_('Esta orden ya fue pagada.'))
        if session.state in ('cancelled', 'expired', 'superseded'):
            raise UserError(_(
                'Este link de pago ya no está disponible. Solicita uno '
                'nuevo.'))
        if session._bestpay_is_expired():
            session._bestpay_mark_expired()
            raise UserError(_(
                'Este link de pago venció. Solicita un nuevo link de pago.'))
        if session.selection_attempts >= 25:
            raise UserError(_(
                'Se hicieron demasiados intentos con este link. Solicita '
                'uno nuevo.'))

        session.write({
            'selection_attempts': session.selection_attempts + 1,
            'last_activity_at': fields.Datetime.now(),
        })

        method_key = (method_key or '').strip()
        if method_key not in session._bestpay_get_method_keys():
            _logger.warning(
                "[BESTPAY CHECKOUT] Método no permitido %s en sesión %s.",
                method_key, session.name,
            )
            raise UserError(_(
                'El método de pago elegido no está permitido para esta '
                'orden.'))

        provider, method = self.get_method(method_key)
        partner = session.bestpay_client_id.sudo()
        if provider not in partner.allowed_provider_ids:
            raise UserError(_(
                'El proveedor de pago no está permitido para este cliente.'))
        if method.bestpay_selector_mode != 'hosted':
            raise UserError(_(
                'El método de pago no está disponible en el selector.'))

        # Si ya hay un intento abierto con el mismo método, se reutiliza.
        current = session.selected_transaction_id
        if current and current.state in ('draft', 'pending') and \
                current.provider_id.id == provider.id and \
                current.payment_method_id.id == method.id:
            session.write({
                'state': 'in_progress',
                'last_activity_at': fields.Datetime.now(),
            })
            return current, current._bestpay_get_checkout_url()

        # Al cambiar de método, se cierra el intento anterior. Nunca se corta
        # un C2P que el banco está procesando.
        for other in session.transaction_ids.filtered(
                lambda tx: tx.state in ('draft', 'pending')):
            if getattr(other.payment_method_id, 'code', '') == 'bdv_c2p' and \
                    getattr(other, 'bdv_c2p_status', False) == 'processing':
                raise UserError(_(
                    'Hay un cobro C2P en proceso. Espera el resultado antes '
                    'de cambiar de método.'))
            other.write({
                'state': 'no_pagado',
                'bestpay_unpaid_reason': (
                    'El pagador cambió de método de pago.'),
                'state_message': (
                    'Cerrada porque el pagador eligió otro método.'),
            })

        transaction = self._create_transaction(session, provider, method)
        order_payload = session._bestpay_get_order_payload()
        try:
            bank_data = transaction._bestpay_process_transaction_with_bank(
                order_payload)
        except Exception as error:
            _logger.exception(
                "[BESTPAY CHECKOUT] Error procesando la TX %s: %s",
                transaction.reference, error,
            )
            try:
                transaction._set_error(
                    'No se pudo iniciar el pago: %s' % error)
            except Exception:
                transaction.write({
                    'state': 'error',
                    'state_message': 'No se pudo iniciar el pago: %s' % error,
                })
            raise UserError(_(
                'No se pudo iniciar el pago con el método elegido. Intenta '
                'nuevamente.'))

        if bank_data and bank_data.get('error'):
            error_message = bank_data['error']
            try:
                transaction._set_error(error_message)
            except Exception:
                transaction.write({
                    'state': 'error',
                    'state_message': error_message,
                })
            raise UserError(error_message)

        if transaction.state == 'draft':
            transaction._set_pending(
                state_message='Link de pago emitido, pendiente de pago.')

        # Si el proveedor confirmó el pago durante el procesamiento, la
        # sesión ya quedó pagada y no debe volver a "en proceso".
        if session.state != 'paid':
            session.write({
                'state': 'in_progress',
                'selected_transaction_id': transaction.id,
                'selected_provider_id': provider.id,
                'selected_method_id': method.id,
                'selected_method_key': method_key,
                'last_activity_at': fields.Datetime.now(),
            })

        payment_link = transaction._bestpay_get_checkout_url()
        if not payment_link and bank_data:
            payment_link = bank_data.get('payment_link')
        _logger.info(
            "[BESTPAY CHECKOUT] Sesión %s eligió %s (TX %s).",
            session.name, method_key, transaction.reference,
        )
        return transaction, payment_link

    def _create_transaction(self, session, provider, method):
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')
        reference = f"BPAY-{session.external_reference}-{stamp}"
        payload = session._bestpay_get_order_payload()
        # Solo Pago Móvil usa el teléfono del pagador para conciliar.
        if method.code == 'bdv_pagomovil' and session.customer_phone:
            payload['customer_phone'] = session.customer_phone
        return self.env['payment.transaction'].sudo().create({
            'reference': reference,
            'amount': session.transaction_amount or session.amount,
            'currency_id': (
                session.transaction_currency_id.id
                if session.transaction_currency_id else session.currency_id.id
            ),
            'provider_id': provider.id,
            'payment_method_id': method.id,
            'partner_id': session.bestpay_client_id.id,
            'bestpay_client_id': session.bestpay_client_id.id,
            'external_reference': session.external_reference,
            'client_note': session.client_note,
            'payment_request_payload': payload,
            'amount_ves': session.amount_ves,
            'exchange_rate_bcv': session.exchange_rate_bcv,
            'is_recalculable_ves': session.is_recalculable_ves,
            'bestpay_session_id': session.id,
            'bestpay_method_key': f"{provider.code}:{method.code}",
            'bestpay_selection_source': 'hosted_selector',
            'bestpay_flow_type': method.bestpay_selector_flow or 'redirect',
        })
