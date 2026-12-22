# -*- coding: utf-8 -*-
import json

from odoo import api, SUPERUSER_ID

from odoo.addons.bestpay_cashea.services.cashea_payload import (
    compact_request_summary,
    compact_response_summary,
)


def _json(value):
    if value in (None, False, ''):
        return None
    try:
        return json.loads(value)
    except Exception:
        return value


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    Tx = env['payment.transaction'].sudo()
    Log = env['bestpay.cashea.log'].sudo()
    txs = Tx.search([('provider_id.code', '=', 'cashea')])
    for tx in txs:
        vals = {}
        if tx.bank_in_log and 'CASHEA' in tx.bank_in_log:
            vals['bank_in_log'] = False
        if tx.bank_out_log and 'CASHEA' in tx.bank_out_log:
            vals['bank_out_log'] = False
        if vals:
            tx.write(vals)

        plan_response = _json(tx.cashea_plan_response)
        if plan_response and not tx.cashea_installment_ids:
            try:
                tx._cashea_sync_installments_from_plan(plan_response)
            except Exception:
                pass
        try:
            tx._cashea_apply_installment_statuses()
        except Exception:
            pass

        if not tx.cashea_audit_ids:
            try:
                if tx.cashea_plan_response:
                    tx._cashea_audit(
                        'plan_simulated', 'Plan de pagos simulado',
                        occurred_at=tx.create_date)
                if tx.cashea_order_id:
                    tx._cashea_audit(
                        'order_created',
                        f'Orden de Cashea creada #{tx.cashea_order_id}',
                        occurred_at=tx.create_date)
                if tx.cashea_confirmed_at:
                    tx._cashea_audit(
                        'initial_confirmed', 'Pago inicial confirmado',
                        occurred_at=tx.cashea_confirmed_at)
            except Exception:
                pass

        logs = Log.search([('transaction_id', '=', tx.id)])
        for log in logs:
            request = _json(log.request_payload)
            params = _json(log.request_params)
            response = _json(log.response_body)
            compact_request = compact_request_summary(request, params)
            compact_response = compact_response_summary(response)
            log_vals = {
                'request_payload': json.dumps(
                    compact_request, ensure_ascii=False, indent=2)
                    if compact_request else False,
                'request_params': False,
                'response_body': json.dumps(
                    compact_response, ensure_ascii=False, indent=2)
                    if compact_response else False,
            }
            if any(log[field] != value for field, value in log_vals.items()):
                log.write(log_vals)
