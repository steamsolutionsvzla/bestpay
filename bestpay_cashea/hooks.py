# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def post_init_hook(env):
    """Asegura la línea contable del proveedor Cashea al instalar el módulo."""
    provider = env['payment.provider'].sudo().search([
        ('code', '=', 'cashea'),
    ], limit=1)
    if not provider:
        return
    try:
        # El acceso a journal_id dispara el cómputo de account_payment y
        # crea la línea de método de pago del proveedor si ya existe el
        # account.payment.method con código cashea.
        _ = provider.journal_id
        provider.invalidate_recordset(['journal_id'])
        _ = provider.journal_id
    except Exception as error:
        _logger.warning(
            "[CASHEA] No se pudo preparar la línea contable del proveedor: %s",
            error,
        )
