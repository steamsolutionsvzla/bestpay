# -*- coding: utf-8 -*-
import json
import logging
import secrets
from datetime import datetime, timezone

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.addons.bestpay.utils.business_logger import log_business_error
from odoo.addons.bestpay.utils.identity import parse_amount

from ..services.cashea_client import (
    CasheaApiError,
    CasheaConfigError,
    sanitize_for_log,
    sanitize_trace,
)
from ..services.cashea_payload import (
    build_create_order_payload,
    build_installment_rows,
    build_payment_plan_payload,
    compact_request_summary,
    compact_response_summary,
    digits_only,
    extract_down_payment,
    extract_financed_amount,
    extract_plan_id,
    extract_status,
)

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    bestpay_flow_type = fields.Selection(
        selection_add=[('direct_api', 'Direct API (Cashea)')],
        ondelete={'direct_api': 'set default'},
    )

    # Datos de la orden Cashea. Se guardan en la transacción BestPay.
    cashea_order_id = fields.Char(
        string='Orden de Cashea',
        index=True,
        copy=False,
        readonly=True,
    )
    cashea_invoice_id = fields.Char(
        string='Cashea Invoice ID',
        copy=False,
        readonly=True,
    )
    cashea_status = fields.Char(
        string='Estado Cashea',
        index=True,
        copy=False,
        readonly=True,
        help='IN_PROGRESS: orden activa en Cashea (inicial y/o cuotas '
             'pendientes según el contexto). CANCELLED: orden cancelada. '
             'CLOSED: todas las cuotas fueron pagadas.',
    )
    cashea_log_ids = fields.One2many(
        'bestpay.cashea.log',
        'transaction_id',
        string='Logs Cashea',
        readonly=True,
    )
    cashea_installment_ids = fields.One2many(
        'bestpay.cashea.installment',
        'transaction_id',
        string='Pagos del plan',
        readonly=True,
    )
    cashea_audit_ids = fields.One2many(
        'bestpay.cashea.audit',
        'transaction_id',
        string='Auditoría Cashea',
        readonly=True,
    )
    cashea_installment_plan_id = fields.Integer(
        string='Installment Plan ID',
        copy=False,
        readonly=True,
    )
    cashea_payer_identification = fields.Char(
        string='Cédula Pagador Cashea',
        copy=False,
        readonly=True,
    )
    cashea_customer_email = fields.Char(
        string='Email Pagador Cashea',
        copy=False,
        readonly=True,
    )
    cashea_plan_response = fields.Text(
        string='Respuesta Simulación de Plan',
        copy=False,
        readonly=True,
    )
    cashea_order_details = fields.Text(
        string='Detalle Orden Cashea',
        copy=False,
        readonly=True,
    )
    cashea_down_payment = fields.Char(
        string='Pago Inicial Cashea',
        copy=False,
        readonly=True,
    )
    cashea_financed_amount = fields.Char(
        string='Monto Financiado Cashea',
        copy=False,
        readonly=True,
    )
    cashea_down_payment_response = fields.Text(
        string='Respuesta Confirmación Inicial',
        copy=False,
        readonly=True,
    )
    cashea_confirmed_at = fields.Datetime(
        string='Confirmado en Cashea el',
        copy=False,
        readonly=True,
    )
    cashea_last_sync_at = fields.Datetime(
        string='Última Sincronización Cashea',
        copy=False,
        readonly=True,
    )
    cashea_last_request = fields.Text(
        string='Último Request Cashea (sanitizado)',
        copy=False,
        readonly=True,
    )
    cashea_last_response = fields.Text(
        string='Última Response Cashea (sanitizada)',
        copy=False,
        readonly=True,
    )
    cashea_last_error = fields.Text(
        string='Último Error Cashea',
        copy=False,
        readonly=True,
    )

    # Webhook saliente al comercio (mecanismo cifrado del core BestPay).
    cashea_webhook_event_id = fields.Char(
        string='Event ID Webhook Cashea',
        copy=False,
        readonly=True,
    )
    cashea_webhook_state = fields.Selection(
        selection=[
            ('pending', 'Pendiente'),
            ('sent', 'Enviado'),
            ('failed', 'Fallido'),
        ],
        string='Estado Webhook Cashea',
        copy=False,
        readonly=True,
    )
    cashea_webhook_sent_at = fields.Datetime(
        string='Webhook Cashea enviado el',
        copy=False,
        readonly=True,
    )
    cashea_webhook_last_error = fields.Text(
        string='Último error Webhook Cashea',
        copy=False,
        readonly=True,
    )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _cashea_get_partner(self):
        self.ensure_one()
        return (self.bestpay_client_id or self.partner_id).sudo()

    def _cashea_get_provider(self):
        self.ensure_one()
        return self.provider_id.sudo()

    def _cashea_get_client(self):
        self.ensure_one()
        provider = self._cashea_get_provider()
        partner = self._cashea_get_partner()
        if not provider._cashea_is_available_for_partner(partner):
            error = CasheaConfigError(_(
                'Cashea no está configurado correctamente para este comercio.'))
            self._cashea_report_config_error(
                operation='get_client', error=error)
            raise error
        return provider._cashea_get_client(
            partner, trace_callback=self._cashea_log_api_call)

    def _cashea_report_error(self, function_name, error_type, output_data,
                             is_error=True, exc=None, dedupe_key=None,
                             dedupe_minutes=0, operation=None, endpoint=None,
                             http_status=None, http=False, extra_meta=None):
        """Envía un error/evento del flujo Cashea al Event Log/Telegram."""
        self.ensure_one()
        partner = self._cashea_get_partner()
        client_name = partner.name if partner else False
        meta = {
            'proveedor': 'cashea',
            'cliente': client_name,
            'tx': self.reference or '',
            'operacion': operation or '',
        }
        if endpoint:
            meta['endpoint'] = endpoint
        if http_status:
            meta['http_status'] = http_status
        if self.cashea_order_id:
            meta['orden_cashea'] = self.cashea_order_id
        if extra_meta:
            meta.update(extra_meta)
        input_data = {
            'proveedor': 'cashea',
            'cliente': client_name,
            'tx': self.reference or '',
            'operacion': operation or '',
        }
        return log_business_error(
            self.env,
            function_name,
            input_data=input_data,
            output_data=output_data,
            exc=exc,
            is_error=is_error,
            controller='model',
            error_type=error_type,
            http=http,
            meta=meta,
            dedupe_key=dedupe_key,
            dedupe_minutes=dedupe_minutes,
        )

    def _cashea_report_config_error(self, operation='', error=None, http=False):
        self.ensure_one()
        partner = self._cashea_get_partner()
        return self._cashea_report_error(
            function_name='cashea_config_error',
            error_type='CasheaConfigError',
            output_data=str(error) or (
                'Cashea no está configurado correctamente para este comercio.'),
            is_error=True,
            exc=error,
            dedupe_key='cashea_config:%s' % (partner.id if partner else 0),
            dedupe_minutes=60,
            operation=operation,
            http=http,
        )

    def _cashea_report_api_failure(self, entry):
        """Clasifica una llamada HTTP fallida a Cashea y la reporta."""
        self.ensure_one()
        operation = entry.get('operation') or ''
        endpoint = entry.get('endpoint') or ''
        http_status = int(entry.get('http_status') or 0)
        message = str(entry.get('error') or '').strip()
        lower_message = message.lower()
        partner = self._cashea_get_partner()
        partner_id = partner.id if partner else 0
        function_map = {
            'simulate_payment_plan': 'cashea_simulate_payment_plan',
            'create_order': 'cashea_create_order',
            'get_order': 'cashea_get_order',
            'post_create_get_order': 'cashea_post_create_get_order',
            'post_confirm_get_order': 'cashea_post_confirm_get_order',
            'confirm_down_payment': 'cashea_confirm_down_payment',
            'cancel_order': 'cashea_cancel_order',
            'update_order': 'cashea_update_order',
            'update_user_terms': 'cashea_update_user_terms',
        }
        function_name = function_map.get(
            operation, 'cashea_%s' % (operation or 'api_call'))

        if http_status == 0:
            is_timeout = 'timeout' in lower_message
            if operation == 'create_order':
                error_type = (
                    'CasheaAmbiguousCreateTimeout' if is_timeout
                    else 'CasheaAmbiguousCreateError')
                dedupe_key = 'cashea_ambiguous_network:create_order'
            elif operation == 'confirm_down_payment':
                error_type = (
                    'CasheaAmbiguousDownPaymentTimeout' if is_timeout
                    else 'CasheaAmbiguousDownPaymentError')
                dedupe_key = 'cashea_ambiguous_network:confirm_down_payment'
            else:
                error_type = (
                    'CasheaTimeout' if is_timeout else 'CasheaConnectionError')
                dedupe_key = 'cashea_network:%s' % (operation or 'api')
            self._cashea_report_error(
                function_name, error_type,
                message or (
                    'Timeout de conexión con Cashea.' if is_timeout
                    else 'Error de conexión con Cashea.'),
                is_error=True,
                dedupe_key=dedupe_key,
                dedupe_minutes=5 if operation in (
                    'create_order', 'confirm_down_payment') else 10,
                operation=operation, endpoint=endpoint, http=True,
            )
            return

        if http_status in (401, 403):
            self._cashea_report_error(
                function_name, 'CasheaAuthError',
                message or 'Cashea rechazó la autenticación (HTTP %s).'
                % http_status,
                is_error=True,
                dedupe_key='cashea_auth:%s:%s' % (partner_id, http_status),
                dedupe_minutes=60,
                operation=operation, endpoint=endpoint,
                http_status=http_status, http=True,
            )
            return

        if http_status >= 500:
            self._cashea_report_error(
                function_name, 'CasheaHttp5xx',
                message or 'Cashea respondió HTTP %s.' % http_status,
                is_error=True,
                dedupe_key='cashea_http_5xx:%s:%s' % (
                    operation or 'api', http_status),
                dedupe_minutes=15,
                operation=operation, endpoint=endpoint,
                http_status=http_status, http=True,
            )
            return

        business_messages = (
            'user not found',
            'invalid user status',
            'user has insufficient funds',
            'insufficient funds',
        )
        is_business = (
            http_status == 402
            or any(fragment in lower_message for fragment in business_messages)
        )
        expected_cancel = (
            operation == 'cancel_order'
            and 'invalid instalment status' in lower_message
            and bool(self.cashea_confirmed_at)
        )
        if is_business or expected_cancel:
            self._cashea_report_error(
                function_name, 'CasheaBusinessRejection',
                message or 'Rechazo de negocio de Cashea (HTTP %s).'
                % http_status,
                is_error=False,
                operation=operation, endpoint=endpoint,
                http_status=http_status, http=True,
            )
            return

        if operation == 'confirm_down_payment' and http_status == 422:
            error_type = 'CasheaDownPaymentRejected'
            dedupe_key = 'cashea_downpayment_rejected:422'
            dedupe_minutes = 15
        elif http_status == 404:
            error_type = 'CasheaOrderNotFound'
            dedupe_key = 'cashea_not_found:%s' % (operation or 'api')
            dedupe_minutes = 30
        elif http_status == 400:
            error_type = 'CasheaBadRequest'
            dedupe_key = 'cashea_bad_request:%s' % (operation or 'api')
            dedupe_minutes = 30
        else:
            error_type = 'CasheaHttpError'
            dedupe_key = 'cashea_http_error:%s:%s' % (
                operation or 'api', http_status)
            dedupe_minutes = 30
        self._cashea_report_error(
            function_name, error_type,
            message or 'Cashea rechazó la solicitud (HTTP %s).'
            % http_status,
            is_error=True,
            dedupe_key=dedupe_key,
            dedupe_minutes=dedupe_minutes,
            operation=operation, endpoint=endpoint,
            http_status=http_status, http=True,
        )

    def _cashea_log_api_call(self, entry):
        """Guarda la traza resumida de cada llamada HTTP a Cashea."""
        self.ensure_one()
        timestamp = fields.Datetime.to_string(fields.Datetime.now())
        operation = entry.get('operation') or ''
        method = entry.get('method') or ''
        endpoint = entry.get('endpoint') or ''
        http_status = int(entry.get('http_status') or 0)
        success = bool(entry.get('success'))
        duration_ms = int(entry.get('duration_ms') or 0)
        error = entry.get('error') or False
        request_summary = compact_request_summary(
            entry.get('request_payload'), entry.get('request_params'))
        response_summary = compact_response_summary(
            entry.get('response_body'))
        values = {
            'transaction_id': self.id,
            'occurred_at': fields.Datetime.now(),
            'operation': operation,
            'method': method,
            'endpoint': endpoint,
            'http_status': http_status,
            'success': success,
            'duration_ms': duration_ms,
            'request_payload': self._cashea_json(request_summary),
            'request_params': False,
            'response_body': self._cashea_json(response_summary)
                if response_summary not in (None, '') else False,
            'error': error,
        }
        self.env['bestpay.cashea.log'].sudo().create(values)
        if not success:
            self._cashea_report_api_failure(entry)

    def _cashea_audit(self, event_type, description, details=None,
                      occurred_at=None):
        self.ensure_one()
        vals = {
            'transaction_id': self.id,
            'occurred_at': occurred_at or fields.Datetime.now(),
            'event_type': event_type,
            'description': description,
            'user_name': self.env.user.name or '',
        }
        if details:
            vals['details'] = self._cashea_json(sanitize_trace(details))
        return self.env['bestpay.cashea.audit'].sudo().create(vals)

    def _cashea_sync_installments_from_plan(self, response):
        self.ensure_one()
        rows = build_installment_rows(response)
        self.cashea_installment_ids.sudo().unlink()
        if rows:
            vals_list = []
            for row in rows:
                vals_list.append({
                    'transaction_id': self.id,
                    'store_id': row.get('store_id') or False,
                    'installment_number': row.get('installment_number') or 0,
                    'concept': row.get('concept') or 'installment',
                    'scheduled_date': row.get('scheduled_date') or False,
                    'amount': row.get('amount') or 0.0,
                    'status': 'pending',
                    'source': 'plan',
                })
            self.env['bestpay.cashea.installment'].sudo().create(vals_list)
        self._cashea_apply_installment_statuses()

    def _cashea_apply_installment_statuses(self, order_status=None):
        self.ensure_one()
        status = str(order_status or self.cashea_status or '').upper()
        for row in self.cashea_installment_ids:
            if status == 'CANCELLED' or self.state in (
                    'cancel', 'no_pagado'):
                new_status = 'cancelled'
            elif status == 'CLOSED':
                new_status = 'approved'
            elif row.concept == 'initial':
                new_status = (
                    'approved' if self.cashea_confirmed_at else 'pending')
            else:
                new_status = (
                    row.status if row.status in (
                        'approved', 'cancelled') else 'pending')
            if row.status != new_status:
                row.write({'status': new_status})

    def _cashea_sync_installment_order_data(self, order_data):
        self.ensure_one()
        down_payment = extract_down_payment(order_data)
        if down_payment:
            try:
                amount = parse_amount(down_payment)
            except Exception:
                amount = None
            if amount is not None:
                initial = self.cashea_installment_ids.filtered(
                    lambda row: row.concept == 'initial')[:1]
                if initial:
                    initial.write({'amount': amount, 'source': 'order'})
        self._cashea_apply_installment_statuses()

    def _cashea_validate_ready(self):
        self.ensure_one()
        if self.provider_id.code != 'cashea':
            raise UserError(_(
                'Esta transacción no pertenece al proveedor Cashea.'))
        if self.state in ('done', 'cancel', 'error', 'no_pagado'):
            raise UserError(_(
                'Esta transacción ya no está disponible para continuar.'))
        if self.bestpay_session_id and \
                self.bestpay_session_id.currency_id.name != 'USD':
            raise UserError(_(
                'Cashea solo está disponible para pagos en USD.'))
        if self.currency_id.name != 'USD':
            raise UserError(_(
                'Cashea solo está disponible para pagos en USD.'))
        partner = self._cashea_get_partner()
        provider = self._cashea_get_provider()
        if not provider._cashea_is_available_for_partner(partner):
            error = UserError(_(
                'Cashea no está disponible para este comercio. Revisa sus '
                'credenciales y permisos de proveedor.'))
            self._cashea_report_config_error(
                operation='validate_ready', error=error)
            raise error

    @staticmethod
    def _cashea_json(value):
        if value in (None, False, ''):
            return False
        try:
            return json.dumps(value, ensure_ascii=False, indent=2)
        except Exception:
            return str(value)

    @classmethod
    def _cashea_sanitized_json(cls, value):
        if value in (None, False, ''):
            return False
        return cls._cashea_json(sanitize_for_log(value))

    def _cashea_sync_order_values(self, order_data, clear_error=False):
        self.ensure_one()
        old_status = self.cashea_status
        vals = {
            'cashea_order_details': self._cashea_sanitized_json(order_data),
            'cashea_last_response': self._cashea_json(
                compact_response_summary(order_data)),
            'cashea_last_sync_at': fields.Datetime.now(),
        }
        status = extract_status(order_data)
        if status:
            vals['cashea_status'] = status
        down_payment = extract_down_payment(order_data)
        if down_payment:
            vals['cashea_down_payment'] = down_payment
        financed = extract_financed_amount(order_data)
        if financed:
            vals['cashea_financed_amount'] = financed
        if clear_error:
            vals['cashea_last_error'] = False
        self.write(vals)
        if status and old_status and status != old_status:
            self._cashea_audit(
                'status_changed',
                f'Estado de la orden actualizado: {old_status} → {status}',
                {'old_status': old_status, 'new_status': status},
            )
        self._cashea_sync_installment_order_data(order_data)
        return vals

    # ------------------------------------------------------------------
    # Integración con BestPay
    # ------------------------------------------------------------------
    def _bestpay_process_transaction_with_bank(self, api_kwargs):
        if self.provider_id.code != 'cashea':
            return super()._bestpay_process_transaction_with_bank(api_kwargs)

        self.ensure_one()
        partner = self._cashea_get_partner()
        provider = self._cashea_get_provider()
        if not provider._cashea_is_available_for_partner(partner):
            self._cashea_report_config_error(
                operation='process_transaction')
            return {'error': _(
                'Cashea no está configurado correctamente para este comercio.')}
        if self.bestpay_session_id and \
                self.bestpay_session_id.currency_id.name != 'USD':
            return {'error': _(
                'Cashea solo está disponible para pagos en USD.')}
        if self.currency_id.name != 'USD':
            return {'error': _(
                'Cashea solo está disponible para pagos en USD.')}

        base_url = self.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or ''
        checkout_url = (
            f"{base_url}/pago/cashea/checkout/{self.uuid_hash}"
        )
        response_to_client = {
            'status': 'success',
            'transaction_id': self.id,
            'odoo_reference': self.reference,
            'external_reference': self.external_reference,
            'uuid_hash': self.uuid_hash,
            'flow_type': 'direct_api',
            'payment_details': {
                'payment_link': checkout_url,
                'uuid_hash': self.uuid_hash,
                'flow_type': 'direct_api',
            },
        }
        self.write({
            'bestpay_flow_type': 'direct_api',
            'cashea_invoice_id': self.reference,
            'payment_request_response': json.dumps(
                response_to_client, ensure_ascii=False, indent=4),
        })
        return {
            'payment_link': checkout_url,
            'uuid_hash': self.uuid_hash,
            'flow_type': 'direct_api',
        }

    def _bestpay_get_checkout_url(self):
        if self.provider_id.code == 'cashea' and self.uuid_hash:
            base_url = self.env['ir.config_parameter'].sudo().get_param(
                'web.base.url') or ''
            return f"{base_url}/pago/cashea/checkout/{self.uuid_hash}"
        return super()._bestpay_get_checkout_url()

    # ------------------------------------------------------------------
    # Flujo Direct API Cashea
    # ------------------------------------------------------------------
    def _cashea_simulate_plan(self, identification_number):
        self.ensure_one()
        self._cashea_validate_ready()
        identification = digits_only(identification_number)
        if len(identification) < 5:
            raise UserError(_('Ingresa una cédula válida.'))
        partner = self._cashea_get_partner()
        client = self._cashea_get_client()
        payload = build_payment_plan_payload(
            self, partner, identification)
        response = client.simulate_payment_plan(payload)
        plan_id = extract_plan_id(response, default=1)
        try:
            plan_id_int = int(plan_id)
        except (TypeError, ValueError):
            plan_id_int = 1
        self.write({
            'cashea_payer_identification': identification,
            'cashea_plan_response': self._cashea_json(response),
            'cashea_installment_plan_id': plan_id_int,
            'cashea_last_request': self._cashea_json(
                compact_request_summary(payload)),
            'cashea_last_response': self._cashea_json(
                compact_response_summary(response)),
            'cashea_last_error': False,
        })
        self._cashea_sync_installments_from_plan(response)
        self._cashea_audit(
            'plan_simulated',
            'Plan de pagos simulado',
            {'plan_id': plan_id_int, 'installments': len(
                self.cashea_installment_ids)},
        )
        return response

    def _cashea_create_order(self, identification_number, email):
        self.ensure_one()
        self._cashea_validate_ready()
        if self.cashea_order_id:
            raise UserError(_(
                'Ya existe una orden Cashea creada para esta transacción.'))
        identification = digits_only(identification_number)
        if len(identification) < 5:
            raise UserError(_('Ingresa una cédula válida.'))
        email = (email or '').strip()
        if not email:
            raise UserError(_('Ingresa un correo electrónico.'))

        partner = self._cashea_get_partner()
        provider = self._cashea_get_provider()
        client = self._cashea_get_client()
        base_url = self.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or ''
        payload = build_create_order_payload(
            self,
            partner,
            provider,
            identification,
            email,
            installment_plan_id=self.cashea_installment_plan_id or 1,
            invoice_id=self.cashea_invoice_id or self.reference,
            base_url=base_url,
        )
        response = client.create_order(payload)
        order_id = None
        if isinstance(response, dict):
            order_id = response.get('idNumber')
        if order_id in (None, ''):
            error = CasheaApiError(
                _('Cashea no devolvió el idNumber de la orden.'),
                response_data=response,
                endpoint='/web-checkout',
            )
            self._cashea_report_error(
                'cashea_create_order',
                'CasheaMissingOrderId',
                str(error),
                is_error=True,
                exc=error,
                dedupe_key='cashea_protocol:create_order',
                dedupe_minutes=30,
                operation='create_order',
                endpoint='/web-checkout',
                http=True,
            )
            raise error
        order_id = str(order_id)
        vals = {
            'cashea_order_id': order_id,
            'cashea_invoice_id': payload.get('invoiceId'),
            'cashea_payer_identification': identification,
            'cashea_customer_email': email,
            'cashea_installment_plan_id': payload.get('installmentPlanId') or 1,
            'cashea_status': extract_status(response) or 'IN_PROGRESS',
            'cashea_order_details': self._cashea_sanitized_json(response),
            'cashea_last_request': self._cashea_json(
                compact_request_summary(payload)),
            'cashea_last_response': self._cashea_json(
                compact_response_summary(response)),
            'cashea_last_error': False,
        }
        down_payment = extract_down_payment(response)
        if down_payment:
            vals['cashea_down_payment'] = down_payment
        financed = extract_financed_amount(response)
        if financed:
            vals['cashea_financed_amount'] = financed
        self.write(vals)
        self._cashea_sync_installment_order_data(response)
        self._cashea_audit(
            'order_created',
            f'Orden de Cashea creada #{order_id}',
            {
                'order_id': order_id,
                'status': vals.get('cashea_status'),
                'down_payment': down_payment,
                'financed_amount': financed,
            },
        )

        # Refrescar con GET /orders/{idNumber} para obtener el monto exacto
        # del inicial y el detalle real de la orden.
        try:
            fresh = client.get_order(
                order_id, operation='post_create_get_order')
            self._cashea_sync_order_values(fresh, clear_error=True)
            return fresh
        except CasheaApiError as error:
            _logger.warning(
                "[CASHEA] Orden %s creada, pero falló GET /orders: %s",
                order_id, error)
            self.write({'cashea_last_error': str(error)})
            return response

    def _cashea_get_fresh_order(self):
        self.ensure_one()
        if not self.cashea_order_id:
            raise UserError(_('Esta transacción no tiene una orden Cashea.'))
        client = self._cashea_get_client()
        order_data = client.get_order(self.cashea_order_id)
        self._cashea_sync_order_values(order_data, clear_error=True)
        return order_data

    def _cashea_confirm_down_payment(self):
        self.ensure_one()
        self._cashea_validate_ready()
        provider = self._cashea_get_provider()
        if not provider.cashea_allow_test_down_payment:
            raise UserError(_(
                'La confirmación del pago inicial desde BestPay está '
                'deshabilitada. Activa el modo prueba en el proveedor Cashea '
                'para QA/demostración o completa el flujo con el método '
                'definido por el equipo.'))
        if not self.cashea_order_id:
            raise UserError(_('Primero debes crear la orden Cashea.'))

        client = self._cashea_get_client()
        order_data = client.get_order(self.cashea_order_id)
        self._cashea_sync_order_values(order_data, clear_error=True)
        raw_down_payment = (
            extract_down_payment(order_data) or self.cashea_down_payment or '')
        if not raw_down_payment:
            error = UserError(_(
                'Cashea no devolvió el monto del pago inicial de la orden.'))
            self._cashea_report_error(
                'cashea_confirm_down_payment',
                'CasheaInvalidDownPayment',
                str(error),
                is_error=True,
                exc=error,
                dedupe_key='cashea_protocol:confirm_down_payment',
                dedupe_minutes=30,
                operation='confirm_down_payment',
                endpoint='/orders/%s' % self.cashea_order_id,
                http=True,
            )
            raise error
        amount = parse_amount(raw_down_payment)
        if amount <= 0:
            error = UserError(_(
                'El monto del pago inicial devuelto por Cashea no es válido.'))
            self._cashea_report_error(
                'cashea_confirm_down_payment',
                'CasheaInvalidDownPayment',
                str(error),
                is_error=True,
                exc=error,
                dedupe_key='cashea_protocol:confirm_down_payment',
                dedupe_minutes=30,
                operation='confirm_down_payment',
                endpoint='/orders/%s' % self.cashea_order_id,
                http=True,
            )
            raise error
        response = client.confirm_down_payment(
            self.cashea_order_id, amount)
        self.write({
            'cashea_down_payment': str(raw_down_payment),
            'cashea_down_payment_response': self._cashea_sanitized_json(
                response),
            'cashea_confirmed_at': fields.Datetime.now(),
            'cashea_last_error': False,
        })
        self._cashea_apply_installment_statuses()
        self._cashea_audit(
            'initial_confirmed',
            'Pago inicial confirmado',
            {'amount': amount},
        )
        try:
            fresh = client.get_order(
                self.cashea_order_id, operation='post_confirm_get_order')
            self._cashea_sync_order_values(fresh, clear_error=True)
        except CasheaApiError as error:
            _logger.warning(
                "[CASHEA] Pago inicial confirmado, pero falló GET /orders: %s",
                error)
            self.write({'cashea_last_error': str(error)})
        if self.state in ('draft', 'pending'):
            self._set_done()
        self._cashea_notify_merchant(event_type='payment.done')
        return True

    def _cashea_cancel_order_silent(self):
        self.ensure_one()
        if not self.cashea_order_id:
            return
        if self.cashea_status in ('CANCELLED', 'CLOSED'):
            return
        try:
            client = self._cashea_get_client()
            client.cancel_order(self.cashea_order_id)
            self.write({
                'cashea_status': 'CANCELLED',
                'cashea_last_error': False,
            })
            self._cashea_apply_installment_statuses('CANCELLED')
            self._cashea_audit(
                'order_cancelled',
                f'Orden de Cashea cancelada #{self.cashea_order_id}',
            )
        except Exception as error:
            _logger.warning(
                "[CASHEA] No se pudo cancelar la orden %s: %s",
                self.cashea_order_id, error)
            self.write({'cashea_last_error': str(error)})
            if not isinstance(error, (CasheaApiError, CasheaConfigError)):
                self._cashea_report_error(
                    'cashea_cancel_order',
                    'CasheaCancelFailed',
                    str(error),
                    is_error=True,
                    exc=error,
                    dedupe_key='cashea_cancel_failed:%s' % (
                        type(error).__name__),
                    dedupe_minutes=30,
                    operation='cancel_order',
                )

    def write(self, vals):
        res = super().write(vals)
        if vals.get('state') in ('cancel', 'no_pagado') and \
                not self.env.context.get('cashea_skip_cancel'):
            for tx in self:
                if tx.provider_id.code == 'cashea':
                    tx._cashea_apply_installment_statuses()
                    if tx.cashea_order_id \
                            and tx.cashea_status not in (
                                'CANCELLED', 'CLOSED'):
                        tx._cashea_cancel_order_silent()
        return res

    def action_cashea_refresh_order(self):
        for tx in self:
            if tx.provider_id.code != 'cashea' or not tx.cashea_order_id:
                continue
            try:
                tx._cashea_get_fresh_order()
            except (CasheaApiError, CasheaConfigError, UserError) as error:
                tx.write({'cashea_last_error': str(error)})
                raise UserError(str(error))
            except Exception as error:
                tx.write({'cashea_last_error': str(error)})
                tx._cashea_report_error(
                    'cashea_refresh_order',
                    'CasheaUnexpectedException',
                    str(error),
                    is_error=True,
                    exc=error,
                    dedupe_key='cashea_unexpected:cashea_refresh_order',
                    dedupe_minutes=5,
                    operation='refresh_order',
                )
                raise UserError(str(error))
        return True

    # ------------------------------------------------------------------
    # Webhook genérico al comercio
    # ------------------------------------------------------------------
    def _cashea_notify_merchant(self, event_type='payment.done'):
        self.ensure_one()
        partner = self._cashea_get_partner()
        if not partner.webhook_url_3ro or not partner.bestpay_webhook_active:
            return False
        event_id = f"evt_{secrets.token_urlsafe(24)}"
        timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        payload = {
            'event_id': event_id,
            'event_type': event_type,
            'timestamp': timestamp,
            'transaction': {
                'uuid_hash': self.uuid_hash,
                'reference': self.reference,
                'provider': self.provider_id.code,
                'payment_method': (
                    self.payment_method_id.code
                    if self.payment_method_id else False),
                'external_reference': self.external_reference,
                'amount': float(self.amount or 0.0),
                'currency': (
                    self.currency_id.name if self.currency_id else False),
                'amount_ves': float(self.amount_ves or 0.0),
                'exchange_rate_bcv': float(self.exchange_rate_bcv or 0.0),
                'state': self.state,
                'client_note': self.client_note or '',
            },
            'bank_data': {
                'cashea_order_id': self.cashea_order_id or False,
                'cashea_invoice_id': self.cashea_invoice_id or False,
                'cashea_status': self.cashea_status or False,
                'installment_plan_id': self.cashea_installment_plan_id or False,
                'down_payment': self.cashea_down_payment or False,
                'financed_amount': self.cashea_financed_amount or False,
                'confirmed_at': (
                    fields.Datetime.to_string(self.cashea_confirmed_at)
                    if self.cashea_confirmed_at else False),
            },
        }
        if event_type == 'payment.expired':
            payload['reason'] = self.bestpay_unpaid_reason or ''
        try:
            result = self._bestpay_send_encrypted_webhook(payload, partner)
        except Exception as error:
            _logger.exception(
                "[CASHEA WEBHOOK] Error enviando webhook de TX %s", self.id)
            self.write({
                'cashea_webhook_event_id': event_id,
                'cashea_webhook_state': 'failed',
                'cashea_webhook_last_error': str(error),
            })
            self._cashea_report_error(
                'cashea_notify_merchant',
                'CasheaWebhookFailed',
                str(error),
                is_error=False,
                exc=error,
                operation='notify_merchant',
            )
            self._cashea_audit(
                'webhook_failed',
                'Webhook al comercio fallido',
                {'event_type': event_type, 'error': str(error)[:300]},
            )
            return False
        success = bool(result.get('success'))
        error_text = False
        if not success:
            error_text = (
                f"HTTP {result.get('status_code')}: "
                f"{result.get('response')}"
            )[:2000]
        vals = {
            'cashea_webhook_event_id': event_id,
            'cashea_webhook_state': 'sent' if success else 'failed',
        }
        if success:
            vals['cashea_webhook_sent_at'] = fields.Datetime.now()
            vals['cashea_webhook_last_error'] = False
        else:
            vals['cashea_webhook_last_error'] = error_text
        self.write(vals)
        if not success:
            self._cashea_report_error(
                'cashea_notify_merchant',
                'CasheaWebhookFailed',
                error_text or 'Falló el envío del webhook al comercio.',
                is_error=False,
                operation='notify_merchant',
            )
            self._cashea_audit(
                'webhook_failed',
                'Webhook al comercio fallido',
                {'event_type': event_type, 'error': (error_text or '')[:300]},
            )
        else:
            self._cashea_audit(
                'webhook_sent',
                'Webhook al comercio enviado',
                {'event_type': event_type},
            )
        return success

    def _bestpay_schedule_unpaid_notification(self):
        if self.provider_id.code != 'cashea':
            return super()._bestpay_schedule_unpaid_notification()
        self._cashea_notify_merchant(event_type='payment.expired')
        return True
