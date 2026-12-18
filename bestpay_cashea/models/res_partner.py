# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class ResPartner(models.Model):
    _inherit = 'res.partner'

    cashea_store_id = fields.Char(
        string='Cashea Store ID',
        help='ID de tienda asignado por Cashea para este comercio.',
        copy=False,
    )
    cashea_external_client_id = fields.Char(
        string='Cashea External Client ID',
        help='External Client ID asignado por Cashea para este comercio.',
        copy=False,
    )
    cashea_api_key = fields.Char(
        string='Cashea API Key (Backend)',
        help='API Key privada usada por BestPay en el servidor para '
             'autenticarse contra Cashea. No se expone al frontend.',
        groups='base.group_system',
        copy=False,
    )

    def _cashea_missing_credentials(self):
        self.ensure_one()
        missing = []
        if not (self.cashea_store_id or '').strip():
            missing.append(_('Store ID'))
        if not (self.cashea_external_client_id or '').strip():
            missing.append(_('External Client ID'))
        if not (self.cashea_api_key or '').strip():
            missing.append(_('API Key'))
        return missing

    @api.constrains(
        'allowed_provider_ids',
        'cashea_store_id',
        'cashea_external_client_id',
        'cashea_api_key',
    )
    def _check_cashea_credentials(self):
        provider = self.env['payment.provider'].sudo().search([
            ('code', '=', 'cashea'),
        ], limit=1)
        if not provider:
            return
        for partner in self:
            if provider in partner.allowed_provider_ids:
                missing = partner._cashea_missing_credentials()
                if missing:
                    raise ValidationError(_(
                        'Para habilitar Cashea en el comercio %(partner)s '
                        'debe configurar: %(missing)s.',
                        partner=partner.name,
                        missing=', '.join(missing),
                    ))
