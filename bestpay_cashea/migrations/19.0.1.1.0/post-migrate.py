# -*- coding: utf-8 -*-
import json

from odoo import api, SUPERUSER_ID, fields


def _json(value):
    if value in (None, False, ''):
        return None
    try:
        return json.loads(value)
    except Exception:
        return value


def migrate(cr, version):
    """Pasa la traza existente de Cashea a los logs del core."""
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    Logs = env['bestpay.cashea.log'].sudo()
    txs = env['payment.transaction'].sudo().search([
        ('provider_id.code', '=', 'cashea'),
    ])
    for tx in txs:
        logs = Logs.search([('transaction_id', '=', tx.id)], order='id asc')
        if not logs:
            continue
        out_blocks = []
        in_blocks = []
        for log in logs:
            timestamp = fields.Datetime.to_string(log.occurred_at)
            operation = log.operation or ''
            label = operation or log.endpoint or 'cashea'
            out_entry = {
                'fecha': timestamp,
                'operacion': operation,
                'metodo': log.method or '',
                'endpoint': log.endpoint or '',
                'request': _json(log.request_payload),
                'params': _json(log.request_params),
            }
            in_entry = {
                'fecha': timestamp,
                'operacion': operation,
                'http_status': log.http_status or 0,
                'success': bool(log.success),
                'duration_ms': log.duration_ms or 0,
                'response': _json(log.response_body),
                'error': log.error or False,
            }
            out_blocks.append(
                f"=== SALIDA CASHEA · {label} · {timestamp} ===\n"
                f"{json.dumps(out_entry, ensure_ascii=False, indent=2)}\n\n"
            )
            in_blocks.append(
                f"=== ENTRADA CASHEA · {label} · {timestamp} ===\n"
                f"{json.dumps(in_entry, ensure_ascii=False, indent=2)}\n\n"
            )
        vals = {}
        if not tx.bank_out_log and out_blocks:
            vals['bank_out_log'] = ''.join(out_blocks)
        if not tx.bank_in_log and in_blocks:
            vals['bank_in_log'] = ''.join(in_blocks)
        if vals:
            tx.write(vals)
