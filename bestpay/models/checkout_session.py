# -*- coding: utf-8 -*-
import json
import logging
import secrets
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from ..services.checkout_service import BestPayCheckoutService

_logger = logging.getLogger(__name__)


class BestPayCheckoutSession(models.Model):
    """Orden de pago liviana para el selector de métodos de BestPay.

    No es una transacción: no llama al banco, no genera links de pago y no
    existe hasta que el comercio pide el link (idealmente cuando el pagador
    hace clic en "Pagar"). La transacción real se crea recién cuando el
    pagador elige un método.
    """

    _name = 'bestpay.checkout.session'
    _description = 'Sesión de pago BestPay'
    _order = 'create_date desc, id desc'

    # Misma vigencia que los links de pago de BestPay.
    BESTPAY_SESSION_EXPIRATION_HOURS = 48

    _uuid_hash_unique = models.Constraint(
        'UNIQUE(uuid_hash)',
        'El hash público de la sesión de pago debe ser único.',
    )

    name = fields.Char(
        string='Referencia',
        default='Nueva',
        copy=False,
        readonly=True,
    )
    uuid_hash = fields.Char(
        string='Hash público',
        default=lambda self: secrets.token_urlsafe(32),
        required=True,
        index=True,
        copy=False,
        readonly=True,
    )
    checkout_url = fields.Char(
        string='Link de pago',
        compute='_compute_checkout_url',
    )
    bestpay_client_id = fields.Many2one(
        'res.partner',
        string='Cliente API',
        required=True,
        ondelete='cascade',
        index=True,
        domain="[('is_api_client', '=', True)]",
    )
    external_reference = fields.Char(
        string='Referencia Externa',
        required=True,
        index=True,
    )
    amount = fields.Monetary(
        string='Importe',
        currency_field='currency_id',
        required=True,
    )
    currency_id = fields.Many2one(
        'res.currency',
        string='Moneda',
        required=True,
    )
    transaction_amount = fields.Monetary(
        string='Importe para la transacción',
        currency_field='transaction_currency_id',
        readonly=True,
        copy=False,
        help='Monto normalizado que se usa al crear la transacción de pago.',
    )
    transaction_currency_id = fields.Many2one(
        'res.currency',
        string='Moneda para la transacción',
        readonly=True,
        copy=False,
    )
    amount_ves = fields.Monetary(
        string='Importe VES',
        currency_field='currency_ves_id',
    )
    exchange_rate_bcv = fields.Float(
        string='Tasa BCV',
        digits=(12, 2),
    )
    currency_ves_id = fields.Many2one(
        'res.currency',
        string='Moneda VES Auxiliar',
        default=lambda self: self.env['res.currency'].search(
            [('name', '=', 'VES')], limit=1),
    )
    is_recalculable_ves = fields.Boolean(
        string='Recalcular VES al pagar',
        default=False,
    )
    state = fields.Selection(
        selection=[
            ('open', 'Abierta'),
            ('in_progress', 'Pago en proceso'),
            ('paid', 'Pagada'),
            ('expired', 'Vencida'),
            ('cancelled', 'Cancelada'),
            ('superseded', 'Reemplazada'),
        ],
        string='Estado',
        default='open',
        required=True,
        index=True,
    )
    expires_at = fields.Datetime(
        string='Vence el',
        required=True,
        index=True,
    )
    last_activity_at = fields.Datetime(
        string='Última actividad',
        readonly=True,
    )
    allowed_method_keys = fields.Text(
        string='Métodos permitidos',
        default='[]',
        readonly=True,
        copy=False,
        help='Lista JSON de claves proveedor:método disponibles para esta orden.',
    )
    selected_method_key = fields.Char(
        string='Método seleccionado',
        readonly=True,
        index=True,
        copy=False,
    )
    selected_provider_id = fields.Many2one(
        'payment.provider',
        string='Proveedor seleccionado',
        readonly=True,
        copy=False,
    )
    selected_method_id = fields.Many2one(
        'payment.method',
        string='Método de pago seleccionado',
        readonly=True,
        copy=False,
    )
    selected_transaction_id = fields.Many2one(
        'payment.transaction',
        string='Transacción seleccionada',
        readonly=True,
        copy=False,
    )
    transaction_ids = fields.One2many(
        'payment.transaction',
        'bestpay_session_id',
        string='Intentos de pago',
        readonly=True,
    )
    return_url_3ro = fields.Char(
        string='URL de Retorno del Tercero',
        copy=False,
        help='URL del comercio a la que se devuelve al pagador al terminar.',
    )
    client_note = fields.Text(
        string='Nota del Tercero',
        copy=False,
    )
    customer_phone = fields.Char(
        string='Teléfono del Pagador',
        copy=False,
        readonly=True,
        help='Teléfono enviado por el tercero. Se usa para conciliar '
             'Pago Móvil.',
    )
    metadata = fields.Text(
        string='Metadatos',
        readonly=True,
        copy=False,
        help='Datos adicionales de la orden en formato JSON.',
    )
    selection_attempts = fields.Integer(
        string='Intentos de selección',
        default=0,
        readonly=True,
        copy=False,
    )
    company_id = fields.Many2one(
        'res.company',
        string='Compañía',
        default=lambda self: self.env.company,
        index=True,
    )

    # =========================================================================
    # CÓMPUTOS Y UTILIDADES
    # =========================================================================
    @api.depends('uuid_hash')
    def _compute_checkout_url(self):
        base_url = self.env['ir.config_parameter'].sudo().get_param(
            'web.base.url') or ''
        for session in self:
            session.checkout_url = (
                f"{base_url}/pago/bestpay/checkout/{session.uuid_hash}"
                if session.uuid_hash else False
            )

    def _bestpay_get_method_keys(self):
        self.ensure_one()
        try:
            keys = json.loads(self.allowed_method_keys or '[]')
        except (TypeError, ValueError):
            keys = []
        if not isinstance(keys, list):
            return []
        return [str(key).strip() for key in keys if str(key).strip()]

    def _bestpay_set_method_keys(self, keys):
        self.ensure_one()
        clean = []
        for key in keys or []:
            value = str(key).strip()
            if value and value not in clean:
                clean.append(value)
        self.write({
            'allowed_method_keys': json.dumps(clean, ensure_ascii=False),
        })

    def _bestpay_get_methods(self):
        """Métodos visibles en el selector, en el orden configurado."""
        self.ensure_one()
        allowed = set(self._bestpay_get_method_keys())
        methods = BestPayCheckoutService(self.env).get_available_methods(
            self.bestpay_client_id, only_hosted=True)
        return [method for method in methods if method['key'] in allowed]

    def _bestpay_is_expired(self, now=None):
        self.ensure_one()
        now = now or fields.Datetime.now()
        return bool(self.expires_at and self.expires_at <= now)

    def _bestpay_set_name(self):
        for session in self:
            if not session.name or session.name == 'Nueva':
                session.name = f"S-{session.id:06d}"

    def _bestpay_get_order_payload(self):
        self.ensure_one()
        return {
            'session_id': self.id,
            'external_reference': self.external_reference,
            'amount': self.amount,
            'currency': self.currency_id.name,
            'transaction_amount': self.transaction_amount,
            'transaction_currency': (
                self.transaction_currency_id.name
                if self.transaction_currency_id else self.currency_id.name
            ),
            'amount_ves': self.amount_ves,
            'exchange_rate': self.exchange_rate_bcv,
            'note': self.client_note or '',
            'return_url_3ro': self.return_url_3ro or '',
            'selection_source': 'hosted_selector',
            'allowed_method_keys': self._bestpay_get_method_keys(),
        }

    def _bestpay_recalculate_amounts(self):
        """Refresca el equivalente en VES con la tasa BCV vigente."""
        self.ensure_one()
        if not self.amount or not self.currency_id:
            return
        try:
            prepared = BestPayCheckoutService(
                self.env).prepare_order_amounts(
                    self.amount, self.currency_id.name)
        except UserError:
            # Si la tasa no está disponible, se conserva el último valor.
            return
        self.write({
            'transaction_amount': prepared['amount_odoo'],
            'transaction_currency_id': prepared['currency'].id,
            'amount_ves': prepared['amount_ves'],
            'exchange_rate_bcv': prepared['exchange_rate'],
        })

    def _bestpay_close_open_transactions(self, reason, notify=False, keep=None):
        """Cierra intentos abiertos sin tocar el que se está pagando."""
        self.ensure_one()
        for tx in self.transaction_ids.filtered(
                lambda t: t.state in ('draft', 'pending')):
            if keep and tx.id == keep.id:
                continue
            # Nunca cortar un cobro C2P que el banco está procesando.
            if getattr(tx.payment_method_id, 'code', '') == 'bdv_c2p' and \
                    getattr(tx, 'bdv_c2p_status', False) == 'processing':
                _logger.warning(
                    "[BESTPAY CHECKOUT] No se cierra la TX %s: C2P en proceso.",
                    tx.reference,
                )
                continue
            try:
                if notify:
                    tx._bestpay_mark_as_unpaid(reason=reason)
                else:
                    tx.write({
                        'state': 'no_pagado',
                        'bestpay_unpaid_reason': reason,
                        'state_message': reason,
                    })
            except Exception as error:
                _logger.error(
                    "[BESTPAY CHECKOUT] No se pudo cerrar la TX %s: %s",
                    tx.reference, error,
                )

    # =========================================================================
    # TRANSICIONES DE ESTADO
    # =========================================================================
    def _bestpay_mark_paid(self, transaction):
        """Marca la orden como pagada y cierra los intentos hermanos."""
        self.ensure_one()
        if self.state == 'paid':
            return
        self.write({
            'state': 'paid',
            'last_activity_at': fields.Datetime.now(),
            'selected_transaction_id': transaction.id,
            'selected_method_key': transaction.bestpay_method_key or False,
            'selected_provider_id': transaction.provider_id.id,
            'selected_method_id': transaction.payment_method_id.id,
        })
        self._bestpay_close_open_transactions(
            'Cerrada porque la orden ya fue pagada con otro método.',
            notify=False,
            keep=transaction,
        )
        _logger.info(
            "[BESTPAY CHECKOUT] Sesión %s pagada con la TX %s.",
            self.name, transaction.reference,
        )

    def _bestpay_mark_expired(self):
        self.ensure_one()
        if self.state not in ('open', 'in_progress'):
            return
        self.write({
            'state': 'expired',
            'last_activity_at': fields.Datetime.now(),
        })
        self._bestpay_close_open_transactions(
            'Sesión de pago vencida sin completar el pago.',
            notify=True,
        )
        _logger.info("[BESTPAY CHECKOUT] Sesión %s vencida.", self.name)

    def _bestpay_mark_cancelled(self, reason=None):
        self.ensure_one()
        if self.state not in ('open', 'in_progress'):
            return
        reason = reason or 'Sesión cancelada por el comercio.'
        self.write({
            'state': 'cancelled',
            'last_activity_at': fields.Datetime.now(),
        })
        for tx in self.transaction_ids.filtered(
                lambda t: t.state in ('draft', 'pending')):
            if getattr(tx.payment_method_id, 'code', '') == 'bdv_c2p' and \
                    getattr(tx, 'bdv_c2p_status', False) == 'processing':
                continue
            tx.write({
                'state': 'cancel',
                'bestpay_cancel_reason': reason,
                'state_message': reason,
            })
        _logger.info(
            "[BESTPAY CHECKOUT] Sesión %s cancelada: %s", self.name, reason)

    def _bestpay_mark_superseded(self):
        self.ensure_one()
        if self.state == 'paid':
            return
        self.write({
            'state': 'superseded',
            'last_activity_at': fields.Datetime.now(),
        })
        self._bestpay_close_open_transactions(
            'Sesión reemplazada por un nuevo link para la misma orden.',
            notify=False,
        )
        _logger.info(
            "[BESTPAY CHECKOUT] Sesión %s reemplazada por una nueva.",
            self.name,
        )

    # =========================================================================
    # CRON
    # =========================================================================
    @api.model
    def _cron_expire_checkout_sessions(self):
        now = fields.Datetime.now()
        sessions = self.sudo().search([
            ('state', 'in', ('open', 'in_progress')),
            ('expires_at', '<=', now),
        ])
        count = 0
        for session in sessions:
            try:
                session._bestpay_mark_expired()
                count += 1
            except Exception as error:
                _logger.error(
                    "[BESTPAY CHECKOUT CRON] Error expirando la sesión %s: %s",
                    session.name, error,
                )
        _logger.info(
            "[BESTPAY CHECKOUT CRON] %s sesión(es) vencida(s).", count)
        return count
