# -*- coding: utf-8 -*-
from odoo import fields, models


class BestPayCasheaInstallment(models.Model):
    _name = 'bestpay.cashea.installment'
    _description = 'Pago del plan Cashea'
    _order = 'installment_number asc, id asc'

    transaction_id = fields.Many2one(
        'payment.transaction',
        string='Transacción',
        required=True,
        ondelete='cascade',
        index=True,
    )
    store_id = fields.Char(string='Tienda')
    installment_number = fields.Integer(string='#')
    concept = fields.Selection(
        selection=[
            ('initial', 'Inicial'),
            ('installment', 'Cuota'),
        ],
        string='Concepto',
        required=True,
    )
    scheduled_date = fields.Date(string='Fecha programada')
    amount = fields.Float(
        string='Monto',
        digits=(12, 2),
    )
    status = fields.Selection(
        selection=[
            ('approved', 'Aprobado'),
            ('pending', 'Pendiente'),
            ('cancelled', 'Cancelado'),
        ],
        string='Estado',
        default='pending',
        required=True,
    )
    source = fields.Selection(
        selection=[
            ('plan', 'Plan'),
            ('order', 'Orden'),
        ],
        string='Origen',
        default='plan',
    )
