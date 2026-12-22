# -*- coding: utf-8 -*-
import re
from decimal import Decimal, ROUND_HALF_UP

from odoo import _
from odoo.exceptions import UserError

DEFAULT_INSTALLMENT_PLAN = 'DEFAULT_SPLIT'


def digits_only(value):
    return re.sub(r'\D', '', str(value or ''))


def _store_id(partner):
    raw = str(getattr(partner, 'cashea_store_id', '') or '').strip()
    if not raw:
        raise UserError(_('Falta configurar el Store ID de Cashea.'))
    try:
        return int(raw)
    except ValueError as error:
        raise UserError(_(
            'El Store ID de Cashea debe ser numérico.')) from error


def _amount(tx):
    amount = float(tx.amount or 0.0)
    if amount <= 0:
        raise UserError(_('El monto de la transacción debe ser mayor a cero.'))
    return amount


def _product_image_url(tx, base_url):
    base = (base_url or '').strip().rstrip('/')
    partner_id = tx.partner_id.id or 0
    if base and partner_id:
        return f"{base}/web/image/res.partner/{partner_id}/image_128"
    return 'https://www.cashea.app/favicon.ico'


def build_payment_plan_payload(tx, partner, identification_number,
                               installment_plan=None):
    """Payload de simulación de plan (forma documentada en el PDF Direct API)."""
    store_id = _store_id(partner)
    amount = _amount(tx)
    return {
        'identificationNumber': digits_only(identification_number),
        'orders': [{
            'storeId': store_id,
            'products': [{
                'quantity': 1,
                'price': amount,
                'tax': 0,
                'discount': 0,
            }],
        }],
        'installmentPlan': installment_plan or DEFAULT_INSTALLMENT_PLAN,
    }


def build_create_order_payload(tx, partner, provider, identification_number,
                               email, installment_plan_id=None,
                               invoice_id=None, base_url=''):
    """Payload de creación de orden Web Checkout."""
    store_id = _store_id(partner)
    amount = _amount(tx)
    reference = tx.external_reference or tx.reference or f"TX-{tx.id}"
    image_url = _product_image_url(tx, base_url)
    product = {
        'storeId': store_id,
        'enabled': True,
        'name': f"Pedido {reference}",
        'sku': str(reference)[:100],
        'description': (tx.client_note or f"Pago BestPay {reference}")[:500],
        'imageUrl': image_url,
        'quantity': 1,
        'price': amount,
        'tax': 0,
        'discount': 0,
    }
    try:
        plan_id = int(installment_plan_id or 1)
    except (TypeError, ValueError):
        plan_id = 1
    return {
        'identificationNumber': digits_only(identification_number),
        'email': (email or '').strip(),
        'orders': [{
            'storeId': store_id,
            'products': [product],
        }],
        'installmentPlanId': plan_id,
        'invoiceId': (invoice_id or tx.reference or ''),
        'deliveryMethod': (
            getattr(provider, 'cashea_delivery_method', '') or 'IN_STORE'
        ).strip(),
        'externalClientId': str(
            getattr(partner, 'cashea_external_client_id', '') or ''
        ).strip(),
        'deliveryPrice': 0,
        'termsAndConditions': (
            getattr(provider, 'cashea_terms_and_conditions', '') or ''
        ).strip(),
    }


def extract_plan_id(response, default=1):
    """Busca un installmentPlanId en la respuesta de simulación."""
    if isinstance(response, dict):
        value = response.get('installmentPlanId')
        if value not in (None, ''):
            return value
        for item in response.values():
            found = extract_plan_id(item, default=False)
            if found not in (False, None, ''):
                return found
    elif isinstance(response, list):
        for item in response:
            found = extract_plan_id(item, default=False)
            if found not in (False, None, ''):
                return found
    return default


def _order_details(response):
    if not isinstance(response, dict):
        return {}
    details = response.get('orderDetails')
    if isinstance(details, dict):
        return details
    return response


def extract_status(response):
    if isinstance(response, dict):
        return str(response.get('status') or '').strip() or False
    return False


def extract_down_payment(response):
    details = _order_details(response)
    if isinstance(details, dict):
        value = details.get('downPayment')
        if value not in (None, ''):
            return str(value)
        orders = details.get('orders')
        if isinstance(orders, list) and orders:
            first = orders[0]
            if isinstance(first, dict) and first.get('downPayment') not in (
                    None, ''):
                return str(first.get('downPayment'))
    if isinstance(response, dict) and response.get('downPayment') not in (
            None, ''):
        return str(response.get('downPayment'))
    return ''


def extract_financed_amount(response):
    details = _order_details(response)
    if isinstance(details, dict):
        value = details.get('financedAmount')
        if value not in (None, ''):
            return str(value)
        orders = details.get('orders')
        if isinstance(orders, list) and orders:
            first = orders[0]
            if isinstance(first, dict) and first.get('financedAmount') not in (
                    None, ''):
                return str(first.get('financedAmount'))
    if isinstance(response, dict) and response.get('financedAmount') not in (
            None, ''):
        return str(response.get('financedAmount'))
    return ''


def normalize_plan_stores(response):
    """Convierte la respuesta de simulación en una lista uniforme para la UI."""
    if isinstance(response, list):
        items = response
    elif isinstance(response, dict):
        wrapped = response.get('stores') or response.get('orders')
        items = wrapped if isinstance(wrapped, list) else [response]
    else:
        items = []
    stores = []
    for item in items:
        if not isinstance(item, dict):
            continue
        installments = (
            item.get('installments')
            or item.get('cuotas')
            or item.get('paymentPlan')
            or []
        )
        if isinstance(installments, list) and installments:
            stores.append({
                'store_id': item.get('storeId') or item.get('store_id'),
                'installments': installments,
            })
    return stores


def _parse_scheduled_date(value):
    if not value:
        return False
    text = str(value).strip()
    if len(text) >= 10 and text[4] == '-' and text[7] == '-':
        return text[:10]
    try:
        from datetime import datetime
        return datetime.fromisoformat(
            text.replace('Z', '+00:00')).date().isoformat()
    except Exception:
        return False


def build_installment_rows(response):
    """Construye filas de pagos del plan para la tabla Cashea."""
    stores = normalize_plan_stores(response)
    rows = []
    for store in stores:
        initial = None
        regular = []
        for item in store.get('installments') or []:
            if not isinstance(item, dict):
                continue
            raw_number = (
                item.get('installmentNumber')
                if item.get('installmentNumber') is not None
                else item.get('number')
            )
            try:
                number = int(raw_number)
            except (TypeError, ValueError):
                number = None
            try:
                raw_amount = float(item.get('amount') or 0)
            except (TypeError, ValueError):
                raw_amount = 0.0
            entry = {
                'store_id': str(store.get('store_id') or ''),
                'installment_number': number if number is not None else 0,
                'concept': 'initial' if number == 0 else 'installment',
                'scheduled_date': _parse_scheduled_date(
                    item.get('scheduledPaymentDate')
                    or item.get('date')),
                'amount': raw_amount,
            }
            if number == 0:
                initial = entry
            else:
                regular.append(entry)
        if regular:
            amounts = []
            for entry in regular:
                try:
                    amounts.append(Decimal(str(entry['amount'] or 0)))
                except Exception:
                    amounts.append(Decimal('0'))
            total = sum(amounts, Decimal('0'))
            rounded = [
                amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                for amount in amounts
            ]
            difference = (
                total - sum(rounded, Decimal('0'))
            ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if rounded and difference:
                rounded[-1] += difference
            for entry, amount in zip(regular, rounded):
                entry['amount'] = float(amount)
        if initial:
            rows.append(initial)
        rows.extend(regular)
    rows.sort(key=lambda row: row.get('installment_number', 0))
    return rows


def compact_request_summary(payload, params=None):
    """Resumen mínimo del request a Cashea, sin PII ni productos completos."""
    summary = {}
    if isinstance(payload, dict):
        for key in ('amount', 'currency', 'external_reference'):
            if payload.get(key) not in (None, ''):
                summary[key] = payload.get(key)
        orders = payload.get('orders')
        if isinstance(orders, list) and orders and isinstance(orders[0], dict):
            first_order = orders[0]
            if first_order.get('storeId') is not None:
                summary['store_id'] = first_order.get('storeId')
            products = first_order.get('products')
            if isinstance(products, list) and products:
                summary['products_count'] = len(products)
                first_product = (
                    products[0] if isinstance(products[0], dict) else {})
                for key in ('quantity', 'price', 'tax', 'discount'):
                    if first_product.get(key) is not None:
                        summary['product_' + key] = first_product.get(key)
        for key in (
            'installmentPlan', 'installmentPlanId', 'invoiceId',
            'deliveryMethod', 'externalClientId', 'deliveryPrice',
        ):
            if payload.get(key) not in (None, ''):
                summary[key] = payload.get(key)
    if params:
        safe_params = {
            key: value for key, value in params.items()
            if str(key).lower() not in (
                'identificationnumber', 'identification_number', 'email')
        }
        if safe_params:
            summary['params'] = safe_params
    return summary or None


def compact_response_summary(body):
    """Resumen mínimo del response de Cashea para los logs."""
    if body in (None, '', False):
        return None
    if isinstance(body, list):
        stores = []
        for store in body:
            if not isinstance(store, dict):
                continue
            installments = []
            for item in store.get('installments') or []:
                if not isinstance(item, dict):
                    continue
                inst = {}
                for key in (
                    'installmentNumber', 'amount', 'scheduledPaymentDate',
                ):
                    if item.get(key) is not None:
                        inst[key] = item.get(key)
                installments.append(inst)
            stores.append({
                'storeId': store.get('storeId'),
                'installments': installments,
            })
        return stores or None
    if isinstance(body, dict):
        summary = {}
        for key in (
            'idNumber', 'status', 'downPayment', 'financedAmount',
            'installmentPlanId', 'deliveryMethod', 'externalClientId',
            'message', 'statusCode', 'error',
        ):
            if body.get(key) not in (None, ''):
                summary[key] = body.get(key)
        details = body.get('orderDetails')
        if isinstance(details, dict):
            detail_summary = {}
            for key in (
                'downPayment', 'financedAmount', 'installmentPlanId',
                'deliveryMethod', 'externalClientId',
            ):
                if details.get(key) not in (None, ''):
                    detail_summary[key] = details.get(key)
            orders = details.get('orders')
            if isinstance(orders, list) and orders and isinstance(
                    orders[0], dict):
                first_order = orders[0]
                for key in (
                    'idNumber', 'storeId', 'invoiceId', 'channel',
                    'downPayment', 'financedAmount',
                ):
                    if first_order.get(key) not in (None, ''):
                        detail_summary[key] = first_order.get(key)
                data = first_order.get('data')
                if isinstance(data, dict):
                    for key in (
                        'deliveryMethod', 'deliveryPrice', 'externalClientId',
                    ):
                        if data.get(key) not in (None, ''):
                            detail_summary['data_' + key] = data.get(key)
            if detail_summary:
                summary['orderDetails'] = detail_summary
        return summary or None
    return str(body)[:500]
