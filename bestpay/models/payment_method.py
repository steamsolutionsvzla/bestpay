# -*- coding: utf-8 -*-
from odoo import fields, models


class PaymentMethod(models.Model):
    _inherit = 'payment.method'

    bestpay_selector_mode = fields.Selection(
        selection=[
            ('hosted', 'Mostrar en el selector de BestPay'),
            ('direct_link', 'Solo link directo'),
            ('hidden', 'Oculto'),
        ],
        string='Modo en BestPay',
        default='hidden',
        required=True,
        help='Define cómo se expone este método en el checkout de BestPay. '
             '"Mostrar en el selector" lo incluye como botón; "Solo link '
             'directo" lo deja fuera del selector pero permite un link '
             'directo; "Oculto" no lo expone.',
    )
    bestpay_selector_label = fields.Char(
        string='Etiqueta en el selector',
        help='Nombre visible para el pagador. Si se deja vacío, se usa el '
             'nombre del método de pago.',
    )
    bestpay_selector_description = fields.Char(
        string='Descripción en el selector',
        help='Texto corto que explica cómo se paga con este método.',
    )
    bestpay_selector_icon = fields.Char(
        string='Icono',
        default='fa-credit-card',
        help='Clase de Font Awesome, por ejemplo fa-mobile-alt o fa-bolt.',
    )
    bestpay_selector_badge = fields.Char(
        string='Etiqueta de estado',
        help='Texto corto que se muestra como distintivo, por ejemplo '
             '"Sujeto a conciliación" o "Pago inmediato".',
    )
    bestpay_selector_flow = fields.Selection(
        selection=[
            ('redirect', 'Redirección'),
            ('direct_data', 'Datos manuales'),
            ('otp_required', 'OTP / clave'),
            ('qr', 'Código QR'),
        ],
        string='Flujo de pago',
        default='redirect',
    )
    bestpay_checkout_display = fields.Selection(
        selection=[
            ('iframe', 'Mostrar dentro de BestPay'),
            ('redirect', 'Redirigir al sitio del proveedor'),
        ],
        string='Presentación del checkout',
        default='redirect',
        required=True,
        help='Define si el formulario del método se muestra embebido en la '
             'página de BestPay o si el pagador sale al sitio del proveedor. '
             'Los métodos de BDV usan "Mostrar dentro de BestPay"; los que '
             'obligan a abrir otra ventana usan "Redirigir".',
    )
    bestpay_selector_sequence = fields.Integer(
        string='Orden en el selector',
        default=10,
    )
