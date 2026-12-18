# -*- coding: utf-8 -*-
import re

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
