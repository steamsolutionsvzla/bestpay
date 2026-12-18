# -*- coding: utf-8 -*-
from odoo import fields, models


class PaymentMethod(models.Model):
    _inherit = 'payment.method'

    bestpay_selector_flow = fields.Selection(
        selection_add=[('direct_api', 'Direct API (Cashea)')],
        ondelete={'direct_api': 'set default'},
    )
