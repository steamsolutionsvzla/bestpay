# -*- coding: utf-8 -*-
from odoo import fields, models


class BestPayCasheaAudit(models.Model):
    _name = 'bestpay.cashea.audit'
    _description = 'Auditoría Cashea'
    _order = 'occurred_at asc, id asc'

    transaction_id = fields.Many2one(
        'payment.transaction',
        string='Transacción',
        required=True,
        ondelete='cascade',
        index=True,
    )
    occurred_at = fields.Datetime(
        string='Fecha y hora',
        default=fields.Datetime.now,
        required=True,
    )
    event_type = fields.Char(string='Evento')
    description = fields.Text(string='Descripción')
    user_name = fields.Char(string='Usuario')
    details = fields.Text(string='Detalle')
