# -*- coding: utf-8 -*-
from odoo import models


class BestPayCheckoutSession(models.Model):
    _inherit = 'bestpay.checkout.session'

    def _bestpay_get_methods(self):
        methods = super()._bestpay_get_methods()
        partner = self.bestpay_client_id.sudo()
        provider = self.env['payment.provider'].sudo().search([
            ('code', '=', 'cashea'),
        ], limit=1)
        if not provider:
            return methods
        cashea_available = (
            self.currency_id.name == 'USD'
            and provider._cashea_is_available_for_partner(partner)
        )
        if cashea_available:
            return methods
        return [
            method for method in methods
            if method.get('provider_code') != 'cashea'
        ]
