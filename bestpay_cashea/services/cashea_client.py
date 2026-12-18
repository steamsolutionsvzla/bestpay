# -*- coding: utf-8 -*-
import json
import logging
import time

import requests
from odoo import _

_logger = logging.getLogger(__name__)

_SENSITIVE_KEYS = {
    'apikey',
    'api_key',
    'authorization',
    'x-forwarded-authorization',
    'private_api_key',
    'public_api_key',
    'email',
    'identificationnumber',
    'identification_number',
    'customer_email',
    'cashea_api_key',
}

_SECRET_KEYS = {
    'apikey',
    'api_key',
    'authorization',
    'x-forwarded-authorization',
    'private_api_key',
    'public_api_key',
    'cashea_api_key',
    'password',
    'token',
    'secret',
}

HTTP_ERROR_MESSAGES = {
    400: 'Solicitud inválida para Cashea. Revisa los datos enviados.',
    401: 'API Key de Cashea inválida o ausente. Revisa el header '
         'Authorization.',
    404: 'Orden no encontrada en Cashea. Verifica el idNumber.',
    422: 'Monto o estado inválido en Cashea. Verifica que el monto del '
         'pago inicial coincida exactamente y que la orden siga activa.',
    500: 'Error interno de Cashea. Contacta soporte indicando el idNumber.',
}


class CasheaConfigError(Exception):
    """Configuración Cashea incompleta o inválida."""


class CasheaApiError(Exception):
    """Error devuelto por la API de Cashea o error de conexión."""

    def __init__(self, message, status_code=None, response_data=None,
                 endpoint=''):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_data = response_data
        self.endpoint = endpoint


def _mask_value(value):
    text = str(value or '')
    if len(text) <= 4:
        return '***'
    return f"{text[:2]}***{text[-2:]}"


def sanitize_for_log(value):
    """Copia un payload eliminando datos sensibles antes de guardarlo."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                cleaned[key] = _mask_value(item)
            else:
                cleaned[key] = sanitize_for_log(item)
        return cleaned
    if isinstance(value, list):
        return [sanitize_for_log(item) for item in value]
    return value


def sanitize_trace(value):
    """Conserva la traza completa de negocio, ocultando solo credenciales."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                cleaned[key] = _mask_value(item)
            else:
                cleaned[key] = sanitize_trace(item)
        return cleaned
    if isinstance(value, list):
        return [sanitize_trace(item) for item in value]
    return value


def _extract_error_message(data):
    if isinstance(data, dict):
        for key in ('message', 'error', 'detail', 'msg'):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, list) and value:
                return '; '.join(str(item) for item in value)
            if isinstance(value, dict):
                nested = _extract_error_message(value)
                if nested:
                    return nested
        errors = data.get('errors')
        if isinstance(errors, list) and errors:
            return '; '.join(str(item) for item in errors)
        if isinstance(errors, dict) and errors:
            return json.dumps(errors, ensure_ascii=False)
    if isinstance(data, str) and data.strip():
        return data.strip()[:500]
    return ''


class CasheaClient(object):
    """Cliente HTTP mínimo para Cashea Web Checkout API."""

    def __init__(self, base_url, api_key, timeout=20, trace_callback=None):
        self.base_url = (base_url or '').strip().rstrip('/')
        self.api_key = (api_key or '').strip()
        self.timeout = timeout or 20
        self.trace_callback = trace_callback
        if not self.base_url:
            raise CasheaConfigError(
                _('Falta configurar la URL de la API de Cashea en el '
                  'proveedor.'))
        if not self.api_key:
            raise CasheaConfigError(
                _('Falta configurar la API Key de Cashea del comercio.'))

    def _notify_trace(self, entry):
        if not self.trace_callback:
            return
        try:
            self.trace_callback(entry)
        except Exception as error:  # nunca romper la llamada por un log
            _logger.warning(
                "[CASHEA API] No se pudo registrar la traza de %s %s: %s",
                entry.get('method'), entry.get('endpoint'), error,
            )

    def _headers(self):
        return {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'Authorization': f'ApiKey {self.api_key}',
        }

    def _request(self, method, path, payload=None, params=None,
                 timeout=None, operation=''):
        url = f"{self.base_url}/{path.lstrip('/')}"
        started = time.time()
        trace_base = {
            'operation': operation or path,
            'method': method,
            'endpoint': path,
            'request_payload': sanitize_trace(payload),
            'request_params': sanitize_trace(params) if params else None,
        }
        try:
            response = requests.request(
                method,
                url,
                json=payload,
                params=params,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except requests.exceptions.Timeout as error:
            elapsed_ms = int((time.time() - started) * 1000)
            _logger.error(
                "[CASHEA API] %s %s: timeout de conexión.", method, path)
            trace_base.update({
                'success': False,
                'http_status': 0,
                'duration_ms': elapsed_ms,
                'response_body': None,
                'error': 'Timeout de conexión con Cashea.',
            })
            self._notify_trace(trace_base)
            raise CasheaApiError(
                _('Cashea no respondió a tiempo. Intenta nuevamente.'),
                endpoint=path,
            ) from error
        except requests.exceptions.RequestException as error:
            elapsed_ms = int((time.time() - started) * 1000)
            _logger.error(
                "[CASHEA API] %s %s: error de conexión: %s",
                method, path, error)
            trace_base.update({
                'success': False,
                'http_status': 0,
                'duration_ms': elapsed_ms,
                'response_body': None,
                'error': str(error),
            })
            self._notify_trace(trace_base)
            raise CasheaApiError(
                _('No se pudo conectar con Cashea. Intenta nuevamente.'),
                endpoint=path,
            ) from error

        elapsed_ms = int((time.time() - started) * 1000)
        body = None
        if response.content:
            try:
                body = response.json()
            except ValueError:
                body = response.text
        _logger.info(
            "[CASHEA API] %s %s -> HTTP %s (%sms)",
            method, path, response.status_code, elapsed_ms,
        )

        error_message = None
        if not response.ok:
            error_message = _extract_error_message(body)
            if not error_message:
                error_message = HTTP_ERROR_MESSAGES.get(
                    response.status_code,
                    _('Cashea rechazó la solicitud (HTTP %s).')
                    % response.status_code,
                )
        trace_base.update({
            'success': bool(response.ok),
            'http_status': response.status_code,
            'duration_ms': elapsed_ms,
            'response_body': sanitize_trace(body),
            'error': error_message,
        })
        self._notify_trace(trace_base)

        if not response.ok:
            message = error_message or response.reason or ''
            raise CasheaApiError(
                message,
                status_code=response.status_code,
                response_data=body,
                endpoint=path,
            )
        return body

    def simulate_payment_plan(self, payload):
        return self._request(
            'POST', '/web-checkout/payment-plan', payload=payload,
            operation='simulate_payment_plan')

    def create_order(self, payload):
        return self._request(
            'POST', '/web-checkout', payload=payload, operation='create_order')

    def get_order(self, id_number, operation='get_order'):
        return self._request(
            'GET', f'/orders/{id_number}', operation=operation)

    def update_order(self, id_number, payload):
        return self._request(
            'PUT', f'/orders/{id_number}', payload=payload,
            operation='update_order')

    def cancel_order(self, id_number):
        return self._request(
            'DELETE', f'/orders/{id_number}', operation='cancel_order')

    def confirm_down_payment(self, id_number, amount):
        return self._request(
            'POST',
            f'/orders/{id_number}/down-payment',
            payload={'amount': amount},
            operation='confirm_down_payment',
        )

    def update_user_terms(self, identification_number, tnc):
        return self._request(
            'PATCH',
            '/users',
            payload={'TnC': tnc},
            params={'identificationNumber': identification_number},
            operation='update_user_terms',
        )
