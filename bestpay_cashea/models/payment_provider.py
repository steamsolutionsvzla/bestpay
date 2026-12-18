# -*- coding: utf-8 -*-
from odoo import fields, models

from ..services.cashea_client import CasheaClient


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('cashea', 'Cashea')],
        ondelete={'cashea': 'set default'},
    )
    cashea_api_url = fields.Char(
        string='URL API Cashea',
        default='https://external.cashea.app',
        help='URL base de Web Checkout Direct API. Configurable para '
             'pruebas o producción.',
    )
    cashea_api_timeout = fields.Integer(
        string='Timeout API Cashea (segundos)',
        default=20,
    )
    cashea_delivery_method = fields.Char(
        string='Método de entrega Cashea',
        default='IN_STORE',
        help='Valor enviado en deliveryMethod al crear la orden.',
    )
    cashea_terms_and_conditions = fields.Text(
        string='Términos y condiciones (payload Cashea)',
        default='Acepto los términos y condiciones de Cashea.',
        help='Texto enviado en termsAndConditions al crear la orden.',
    )
    cashea_allow_test_down_payment = fields.Boolean(
        string='Permitir confirmación de inicial en modo prueba',
        default=False,
        groups='base.group_system',
        help='Solo para QA/demostración: permite confirmar el pago inicial '
             'desde el formulario sin cobrar realmente el inicial. No usar '
             'en producción hasta definir la recolección del pago inicial.',
    )

    def _cashea_get_config(self, partner):
        self.ensure_one()
        partner = partner.sudo()
        return {
            'base_url': (self.cashea_api_url or '').strip(),
            'api_key': (partner.cashea_api_key or '').strip(),
            'store_id': str(partner.cashea_store_id or '').strip(),
            'external_client_id': str(
                partner.cashea_external_client_id or '').strip(),
            'timeout': self.cashea_api_timeout or 20,
        }

    def _cashea_is_available_for_partner(self, partner):
        """True si el comercio tiene Cashea permitida y completa."""
        self.ensure_one()
        if self.code != 'cashea' or self.state == 'disabled':
            return False
        if not partner:
            return False
        partner = partner.sudo()
        if self.id not in partner.allowed_provider_ids.ids:
            return False
        config = self._cashea_get_config(partner)
        return bool(
            config['base_url']
            and config['api_key']
            and config['store_id']
            and config['external_client_id']
        )

    def _cashea_get_client(self, partner, trace_callback=None):
        self.ensure_one()
        config = self._cashea_get_config(partner)
        return CasheaClient(
            base_url=config['base_url'],
            api_key=config['api_key'],
            timeout=config['timeout'],
            trace_callback=trace_callback,
        )
