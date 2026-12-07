# -*- coding: utf-8 -*-
from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    """Activa los métodos de BDV en el selector de BestPay.

    El registro de Pago Móvil quedó marcado como noupdate=True en
    ``ir_model_data`` en instalaciones anteriores, por lo que el XML no
    actualiza sus campos. La migración los fija por código, sin depender del
    XML ID.
    """
    if not version:
        return

    env = api.Environment(cr, SUPERUSER_ID, {})
    methods = env['payment.method']
    values_by_code = {
        'bdv_pagomovil': {
            'bestpay_selector_mode': 'hosted',
            'bestpay_selector_label': 'Pago Móvil',
            'bestpay_selector_description': (
                'Reporta tu pago móvil y lo conciliamos'),
            'bestpay_selector_icon': 'fa-mobile-alt',
            'bestpay_selector_badge': 'Sujeto a conciliación',
            'bestpay_selector_flow': 'direct_data',
            'bestpay_checkout_display': 'iframe',
            'bestpay_selector_sequence': 10,
        },
        'bdv_c2p': {
            'bestpay_selector_mode': 'hosted',
            'bestpay_selector_label': 'C2P',
            'bestpay_selector_description': (
                'Paga al instante con tu clave C2P'),
            'bestpay_selector_icon': 'fa-bolt',
            'bestpay_selector_badge': 'Pago inmediato',
            'bestpay_selector_flow': 'otp_required',
            'bestpay_checkout_display': 'iframe',
            'bestpay_selector_sequence': 20,
        },
    }
    for code, values in values_by_code.items():
        method = methods.search([('code', '=', code)], limit=1)
        if method:
            method.write(values)
