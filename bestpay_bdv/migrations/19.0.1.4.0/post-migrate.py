# -*- coding: utf-8 -*-
from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    """Muestra los formularios de BDV dentro de la página de BestPay.

    Los métodos de BDV se renderizan embebidos en el checkout de BestPay para
    que el pagador no salga a otra URL. Mercantil y cualquier otro proveedor
    que requiera abrir su propio sitio conservan el modo "redirect".
    """
    if not version:
        return

    env = api.Environment(cr, SUPERUSER_ID, {})
    methods = env['payment.method']
    for code in ('bdv_pagomovil', 'bdv_c2p'):
        method = methods.search([('code', '=', code)], limit=1)
        if method:
            method.write({'bestpay_checkout_display': 'iframe'})
