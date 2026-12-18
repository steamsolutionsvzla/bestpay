# -*- coding: utf-8 -*-
from odoo import api, fields, models


class BestPayCasheaLog(models.Model):
    _name = 'bestpay.cashea.log'
    _description = 'Traza de llamadas a Cashea Web Checkout'
    _order = 'id asc'

    transaction_id = fields.Many2one(
        'payment.transaction',
        string='Transacción',
        required=True,
        ondelete='cascade',
        index=True,
    )
    occurred_at = fields.Datetime(
        string='Fecha/Hora',
        default=fields.Datetime.now,
        required=True,
    )
    operation = fields.Char(
        string='Operación',
        help='Operación lógica ejecutada: simulate_payment_plan, create_order, '
             'get_order, confirm_down_payment, cancel_order, etc.',
    )
    method = fields.Char(string='Método HTTP')
    endpoint = fields.Char(string='Endpoint')
    http_status = fields.Integer(string='HTTP Status')
    success = fields.Boolean(string='Exitosa')
    duration_ms = fields.Integer(string='Duración (ms)')
    request_payload = fields.Text(string='Request (JSON)')
    request_params = fields.Text(string='Query Params (JSON)')
    response_body = fields.Text(string='Response (JSON)')
    error = fields.Text(string='Error')

    @api.depends('operation', 'endpoint', 'http_status')
    def _compute_display_name(self):
        for log in self:
            label = log.operation or log.endpoint or 'Cashea'
            if log.http_status:
                label = f"{label} [{log.http_status}]"
            log.display_name = label
