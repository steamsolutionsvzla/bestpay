# -*- coding: utf-8 -*-
import logging
import secrets
import json
import base64
from datetime import timedelta
from odoo import models, fields, api, _

from ..utils.business_logger import log_business_error
from ..utils.identity import extract_payer_identity

_logger = logging.getLogger(__name__)

class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    is_bestpay_provider = fields.Boolean(
        string="Es Proveedor BestPay", 
        default=False,
        help="Marque esta casilla si este proveedor/banco es utilizado por la API de BestPay."
    )

class ResPartner(models.Model):
    _inherit = 'res.partner'

    is_api_client = fields.Boolean(
        string="Es Cliente BestPay", 
        help="Indica si este tercero está autorizado para consumir la API de BestPay.",
        default=False
    )

    bestpay_client_id = fields.Char(
        string="BestPay Client ID",
        help="Identificador público para autenticación M2M.",
        copy=False,
    )
    bestpay_client_secret = fields.Char(
        string="BestPay Client Secret",
        help="Credencial privada para autenticación M2M.",
        copy=False,
    )

    bestpay_basic_token = fields.Char(
        string="BestPay Basic Token",
        compute='_compute_bestpay_basic_token',
        store=True,
        readonly=True,
        copy=False,
        index=True,
        help="Token Basic (base64 de client_id:client_secret) generado automáticamente para validación API."
    )

    allowed_provider_ids = fields.Many2many(
        'payment.provider',
        'res_partner_payment_provider_rel',
        'partner_id',
        'provider_id',
        string="Bancos/Pasarelas Permitidas",
        domain="[('is_bestpay_provider', '=', True)]"
    )
    bestpay_selector_enabled = fields.Boolean(
        string="Habilitar selector de métodos de pago",
        default=False,
        help="Permite generar links de pago con la página de selección de "
             "métodos de BestPay. Si está desactivado, el cliente sigue "
             "usando el flujo directo con provider + payment_method.",
    )

    # =========================================================================
    # 🔔 CONFIGURACIÓN DE WEBHOOK Y CIFRADO (Core BestPay)
    # =========================================================================
    webhook_url_3ro = fields.Char(
        string="URL Webhook del Tercero",
        help="URL donde BestPay enviará las notificaciones de pago (ej: Koole)."
    )
    bestpay_webhook_active = fields.Boolean(
        string="Webhook Activo",
        default=True,
        help="Activa o desactiva el envío de webhooks a este cliente."
    )
    bestpay_encryption_key = fields.Char(
        string="Clave de Cifrado BestPay (AES-256)",
        help="Clave en base64 para cifrar/descifrar el body. Se genera automáticamente.",
        copy=False,
    )

    @api.model_create_multi
    def create(self, vals_list):
        """Genera automáticamente una clave de cifrado para nuevos clientes API."""
        from ..lib.crypto_utils import generate_key
        for vals in vals_list:
            if not vals.get('bestpay_encryption_key') and vals.get('is_api_client'):
                vals['bestpay_encryption_key'] = generate_key()
        return super().create(vals_list)

    def write(self, vals):
        """Genera la clave si se activa 'Es Cliente BestPay' y aún no tiene una.

        Solo genera cuando el campo está vacío: nunca pisa una clave existente
        (el cliente podría estar usándola). El administrador debe comunicarla.
        """
        res = super().write(vals)
        if vals.get('is_api_client'):
            from ..lib.crypto_utils import generate_key
            for partner in self:
                if not partner.bestpay_encryption_key:
                    partner.bestpay_encryption_key = generate_key()
                    _logger.info(
                        "[BESTPAY] Clave de cifrado generada al activar cliente API: %s",
                        partner.name,
                    )
        return res

    def action_regenerate_encryption_key(self):
        """Botón para regenerar la clave de cifrado manualmente (Rotación)."""
        self.ensure_one()
        from ..lib.crypto_utils import generate_key
        new_key = generate_key()
        self.write({'bestpay_encryption_key': new_key})
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Clave Regenerada',
                'message': 'Nueva clave generada. Debes comunicarla al cliente por un canal seguro.',
                'type': 'warning',
                'sticky': False,
            }
        }

    @api.depends('bestpay_client_id', 'bestpay_client_secret')
    def _compute_bestpay_basic_token(self):
        for partner in self:
            if partner.bestpay_client_id and partner.bestpay_client_secret:
                raw_credentials = f"{partner.bestpay_client_id}:{partner.bestpay_client_secret}"
                partner.bestpay_basic_token = base64.b64encode(raw_credentials.encode('utf-8')).decode('ascii')
            else:
                partner.bestpay_basic_token = False

class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    # Regla de negocio: el link de pago vence a las 48h desde su creación.
    # Fuente única de verdad para la expiración (controlador, web y cron).
    BESTPAY_LINK_EXPIRATION_HOURS = 48

    def _bestpay_is_link_expired(self, hours=None, now=None):
        """Indica si el link de pago ya venció según la fecha de creación de la transacción.

        Se usa `create_date` (UTC, puesta por el servidor) y no la fecha del
        formulario, porque esa la controla el cliente. Reutilizar la transacción
        no reinicia el contador.
        """
        self.ensure_one()
        hours = self.BESTPAY_LINK_EXPIRATION_HOURS if hours is None else hours
        if not self.create_date:
            return False
        now = now or fields.Datetime.now()
        return self.create_date <= now - timedelta(hours=hours)

    def _bestpay_mark_as_unpaid(self, reason=None, hours=None):
        """Pasa la transacción a 'no_pagado' dejando trazabilidad del motivo."""
        self.ensure_one()
        hours = self.BESTPAY_LINK_EXPIRATION_HOURS if hours is None else hours
        reason = reason or (
            f'Link expirado por tiempo ({hours}h) sin completar el pago.'
        )
        was_already_unpaid = self.state == 'no_pagado'
        self.write({
            'state': 'no_pagado',
            'bestpay_unpaid_reason': reason,
            'state_message': f'Pasada a No pagado: {reason}',
        })
        _logger.info(
            "[BESTPAY] TX %s (%s) pasada a No pagado: %s",
            self.id, self.reference, reason
        )
        # Aviso al cliente API: cada banco lo programa con su propio sistema de
        # webhooks. Solo la primera transición; nunca debe bloquear el cambio de estado.
        if not was_already_unpaid:
            try:
                self._bestpay_schedule_unpaid_notification()
            except Exception as e:
                _logger.error(
                    "[BESTPAY] TX %s: no se pudo programar el aviso de link vencido: %s",
                    self.id, e
                )
                log_business_error(
                    self.env,
                    '_bestpay_mark_as_unpaid',
                    input_data={'tx': self.reference},
                    output_data=(
                        'No se pudo programar el aviso de link vencido: %s' % e
                    ),
                    exc=e,
                    is_error=False,
                    meta={'tx': self.reference},
                )
        return True

    def _bestpay_schedule_unpaid_notification(self):
        """Hook para avisar al cliente API que el link venció.

        El módulo base no conoce el sistema de webhooks de cada banco; los módulos
        de BDV y Mercantil lo implementan y llaman a `super()` para que ambos
        convivan sin pisarse.
        """
        return False

    amount_ves = fields.Monetary(
        string="Importe VES",
        currency_field='currency_ves_id', # Necesitamos apuntar al ID de VES de forma auxiliar
        help="Monto equivalente o complementario en Bolívares."
    )
    exchange_rate_bcv = fields.Float(
        string="Tasa BCV Aplicada",
        digits=(12, 2),
        help="La tasa oficial del BCV utilizada en el momento exacto de crear esta transacción."
    )

    is_recalculable_ves = fields.Boolean(
        string="Recalcular VES al pagar",
        default=False,
        help="Si es True, el monto en VES se actualizará con la tasa del BCV del día en que se procese el pago."
    )
    
    # Campo técnico para que la UI de Odoo sepa cómo formatear el campo amount_ves
    currency_ves_id = fields.Many2one(
        'res.currency', 
        string="Moneda VES Auxiliar", 
        default=lambda self: self.env['res.currency'].search([('name', '=', 'VES')], limit=1)
    )

    uuid_hash = fields.Char(
        string="Hash Único de Transacción",
        copy=False,
        readonly=True,
        index=True,
        help="Hash seguro y único utilizado para exponer la transacción en las URLs de redirección sin revelar el ID."
    )

    bestpay_cancel_reason = fields.Text(
        string="Motivo de cancelación",
        copy=False,
        readonly=True,
        help="Motivo ingresado por el cliente al cancelar la transacción vía API."
    )

    # =========================================================================
    # LINK DE PAGO CON SELECCIÓN DE MÉTODO
    # =========================================================================
    bestpay_session_id = fields.Many2one(
        'bestpay.checkout.session',
        string="Sesión de Checkout BestPay",
        index=True,
        ondelete='set null',
        copy=False,
        readonly=True,
        help="Orden de pago desde la que nació esta transacción cuando el "
             "pagador eligió el método en el selector de BestPay.",
    )
    bestpay_method_key = fields.Char(
        string="Clave del Método (proveedor:método)",
        index=True,
        copy=False,
        readonly=True,
        help="Identificador estable del método elegido, por ejemplo "
             "bdv:bdv_c2p o mer:mer_boton.",
    )
    bestpay_session_link = fields.Char(
        string="Link de la Orden",
        compute='_compute_bestpay_session_link',
        help="Link del selector de métodos desde el que nació esta "
             "transacción. Solo aplica a pagos con selección de método.",
    )
    bestpay_selection_source = fields.Selection(
        selection=[
            ('direct', 'Directo (tercero)'),
            ('hosted_selector', 'Selector BestPay'),
        ],
        string="Origen de la selección",
        default='direct',
        readonly=True,
        copy=False,
    )

    def _compute_bestpay_session_link(self):
        for transaction in self:
            transaction.bestpay_session_link = (
                transaction.bestpay_session_id.checkout_url
                if transaction.bestpay_session_id else False
            )

    def _bestpay_get_checkout_url(self):
        """URL pública donde el pagador continúa el pago.

        Los módulos satélites pueden sobrescribir este método para devolver
        la URL de su banco. El core solo conoce los campos de link públicos.
        """
        self.ensure_one()
        return (
            getattr(self, 'payment_link', False)
            or getattr(self, 'payment_link_client_mer', False)
            or False
        )

    def write(self, vals):
        res = super(PaymentTransaction, self).write(vals)
        # Cuando un banco confirma el pago, la sesión se cierra y los demás
        # intentos de la misma orden dejan de estar disponibles. Esto cubre
        # BDV (conciliación y C2P) y Mercantil sin tocar sus módulos.
        if vals.get('state') == 'done':
            for tx in self:
                if tx.bestpay_session_id:
                    tx.bestpay_session_id.sudo()._bestpay_mark_paid(tx)
        return res

    bestpay_unpaid_reason = fields.Text(
        string="Motivo paso a No pagado",
        copy=False,
        readonly=True,
        help="Razón por la cual la transacción pasó a estado 'no pagado' (expiración de link)."
    )

    state = fields.Selection(
        selection_add=[
            ('no_pagado', 'No pagado'),
        ],
        ondelete={'no_pagado': 'set default'},
    )

    @api.model_create_multi
    def create(self, vals_list):
        """
        Sobrescribimos el create para generar un hash seguro antes de guardar en la BD.
        Odoo 19 utiliza obligatoriamente create_multi (recibe una lista de diccionarios).
        """
        for vals in vals_list:
            # secrets.token_urlsafe(32) genera una cadena aleatoria y segura de ~43 caracteres,
            # perfecta para URLs (usa caracteres A-Z, a-z, 0-9, -, y _).
            if not vals.get('uuid_hash'):
                vals['uuid_hash'] = secrets.token_urlsafe(32)

            if 'payment_request_payload' in vals:
                payload = vals['payment_request_payload']
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except (TypeError, ValueError):
                        payload = {}

                if isinstance(payload, dict):
                    payer_phone, payer_document = extract_payer_identity(payload)
                    if payer_phone and not vals.get('bestpay_payer_phone'):
                        vals['bestpay_payer_phone'] = payer_phone
                    if payer_document and not vals.get('bestpay_payer_document'):
                        vals['bestpay_payer_document'] = payer_document

                if isinstance(payload, (dict, list)):
                    try:
                        vals['payment_request_payload'] = json.dumps(
                            payload, ensure_ascii=False, indent=4)
                    except Exception as e:
                        _logger.error(
                            "[BESTPAY] No se pudo serializar el payload del tercero: %s", e)

        return super(PaymentTransaction, self).create(vals_list)

    def _bestpay_get_payer_identity(self):
        """Devuelve (teléfono, documento) normalizados del pagador.

        Usa los campos indexados y, para transacciones antiguas que todavía no
        los tienen, los extrae en caliente del payload original.
        """
        self.ensure_one()
        phone = self.bestpay_payer_phone or ''
        document = self.bestpay_payer_document or ''

        if (not phone or not document) and self.payment_request_payload:
            payload = {}
            try:
                payload = json.loads(self.payment_request_payload)
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            extracted_phone, extracted_document = extract_payer_identity(payload)
            phone = phone or extracted_phone
            document = document or extracted_document

        return phone, document


    def _get_bcv_rate_or_fetch(self):
        """
        Busca la tasa de hoy. Si no existe, ejecuta el scraping 
        en tiempo real para traerla y guardarla antes de proceder.
        """
        self.ensure_one()
        today = fields.Date.today()
        currency_ves = self.env['res.currency'].search([('name', '=', 'VES')], limit=1)
        
        # Intentar buscar la tasa de hoy
        rate_row = self.env['res.currency.rate'].search([
            ('currency_id', '=', currency_ves.id),
            ('name', '=', today)
        ], limit=1)
        
        if not rate_row:
            _logger.info("[BESTPAY] Tasa de hoy no encontrada. Ejecutando actualización en tiempo real...")
            # Llamamos a tu función del Cron bajo demanda
            self.env['res.currency']._update_bcv_rate()
            # Volvemos a buscar
            rate_row = self.env['res.currency.rate'].search([
                ('currency_id', '=', currency_ves.id),
                ('name', '=', today)
            ], limit=1)
            
        # Si aun así no hay (ej. caída de la web del BCV), usamos la última disponible históricamente
        if not rate_row:
            rate_row = self.env['res.currency.rate'].search([
                ('currency_id', '=', currency_ves.id)
            ], order='name desc', limit=1)

        if not rate_row:
            log_business_error(
                self.env,
                '_get_bcv_rate_or_fetch',
                output_data=(
                    'No hay ninguna tasa BCV disponible (ni la de hoy ni una '
                    'histórica). Se usa 1.0 como respaldo y los montos pueden '
                    'quedar incorrectos.'
                ),
                is_error=True,
                error_type='BCVRateMissing',
                dedupe_key='bestpay_bcv_no_rate',
                dedupe_minutes=60,
                meta={'servicio': 'BCV'},
            )
            return 1.0

        return rate_row.rate
    
    def _bestpay_action_recalculate_jit_ves(self):
        """
        [MÓDULO PRINCIPAL]
        Recálculo JIT corregido: Multiplica el monto original por la tasa directa 
        de la divisa correspondiente a la transacción.
        """
        self.ensure_one()
        if not self.is_recalculable_ves:
            return

        _logger.info("[BESTPAY CORE] Ejecutando recálculo JIT adaptado a divisa origen para Tx: %s", self.reference)
        
        today = fields.Date.today()
        currency_ves = self.env['res.currency'].search([('name', '=', 'VES')], limit=1)
        
        # 1. Validar/Actualizar la tasa en BD local
        latest_rate_ves = self.env['res.currency.rate'].search([
            ('currency_id', '=', currency_ves.id), ('name', '=', today), ('company_id', '=', self.env.company.id)
        ], limit=1)

        if not latest_rate_ves:
            self.env['res.currency']._update_bcv_rate()
            latest_rate_ves = self.env['res.currency.rate'].search([
                ('currency_id', '=', currency_ves.id), ('name', '=', today), ('company_id', '=', self.env.company.id)
            ], limit=1)

        if not latest_rate_ves:
            latest_rate_ves = self.env['res.currency.rate'].search([('currency_id', '=', currency_ves.id)], order='name desc', limit=1)

        tasa_bcv_ves = latest_rate_ves.rate if latest_rate_ves else 0.0

        if tasa_bcv_ves <= 0:
            log_business_error(
                self.env,
                '_bestpay_action_recalculate_jit_ves',
                input_data={'tx': self.reference},
                output_data=(
                    'La tasa BCV disponible es 0; no se pudo recalcular el '
                    'monto en VES de la transacción.'
                ),
                is_error=True,
                error_type='BCVRateZero',
                dedupe_key='bestpay_bcv_zero_rate',
                dedupe_minutes=60,
                meta={'servicio': 'BCV', 'tx': self.reference},
            )
            return

        monto_original = self.amount
        nuevo_monto_ves = 0.0
        tasa_final_guardar = tasa_bcv_ves

        # CASO USD
        if self.currency_id.name == 'USD':
            nuevo_monto_ves = round(monto_original * tasa_bcv_ves, 2)
            tasa_final_guardar = tasa_bcv_ves

        # CASO EUR
        elif self.currency_id.name == 'EUR':
            currency_eur = self.env['res.currency'].search([('name', '=', 'EUR')], limit=1)
            latest_rate_eur = self.env['res.currency.rate'].search([
                ('currency_id', '=', currency_eur.id)
            ], order='name desc', limit=1)
            
            tasa_eur_en_usd = latest_rate_eur.rate if latest_rate_eur else 1.0
            
            # Re-calculamos pasando por la simulación estricta de Odoo
            monto_usd_simulado = round(monto_original / tasa_eur_en_usd, 2)
            nuevo_monto_ves = round(monto_usd_simulado * tasa_bcv_ves, 2)
            
            # Forzamos la tasa al despeje real de lo que se va a guardar
            tasa_final_guardar = round(nuevo_monto_ves / monto_original, 4)

        # 4. Guardar datos respetando la correlación de la divisa original
        if nuevo_monto_ves > 0:
            self.write({
                'amount_ves': nuevo_monto_ves,
                'exchange_rate_bcv': tasa_final_guardar
            })
            _logger.info("[BESTPAY CORE] Recálculo exitoso. Moneda: %s. Tasa Directa: %s. Monto: %s VES", self.currency_id.name, tasa_final_guardar, nuevo_monto_ves)

    # Datos de origen del tercero
    bestpay_client_id = fields.Many2one(
        'res.partner', 
        string="Cliente API (BestPay)",
        domain="[('is_api_client', '=', True)]"
    )
    external_reference = fields.Char(
        string="Referencia Externa (Tercero)", 
        help="ID de la orden, factura o referencia del sistema del tercero."
    )
    client_note = fields.Text(string="Nota del Tercero")

    # Flexibilidad para el flujo del banco destino
    bestpay_flow_type = fields.Selection([
        ('redirect', 'Redirección a URL (Link)'),
        ('qr', 'Código QR'),
        ('direct_data', 'Datos Manuales (Pago Móvil / Transferencia)'),
        ('otp_required', 'Requiere Código SMS/OTP de confirmación')
    ], string="Tipo de Flujo del Banco", default='redirect')

    # Datos dinámicos devueltos procesados
    bank_in_log = fields.Text(
        string="Datos de Entrada del Banco",
        help="Datos de entrada del banco para esta transacción.",
    )
    
    bank_out_log = fields.Text(
        string="Datos de Salida al Banco", 
        help="Datos de salida al banco para esta transacción."
    )

    payment_request_payload = fields.Text(
        string="Payload de Solicitud API",
        readonly=True,
        help="Cuerpo completo (JSON/Dict) enviado por el tercero para originar la transacción."
    )

    # Identidad normalizada del pagador que el tercero envía en el create.
    # Se usa para casar los avisos bancarios que solo traen el teléfono/cédula
    # del pagador (Pago Móvil) sin depender del teléfono del comercio.
    bestpay_payer_phone = fields.Char(
        string="Teléfono Pagador (Normalizado)",
        index=True,
        copy=False,
        readonly=True,
        help="Teléfono del pagador normalizado a 10 dígitos, extraído del payload del tercero.",
    )
    bestpay_payer_document = fields.Char(
        string="Documento Pagador (Normalizado)",
        index=True,
        copy=False,
        readonly=True,
        help="Cédula/documento del pagador normalizado, extraído del payload del tercero.",
    )

    payment_request_response = fields.Text(
        string="Respuesta de Solicitud API",
        readonly=True,
        help="Respuesta completa (JSON/Dict) enviada al tercero tras enviar la solicitud."
    )

    def _bestpay_process_transaction_with_bank(self, api_kwargs):
        """
        Punto de entrada base. Si ningún módulo satélite hereda este método
        para procesar un proveedor específico, se caerá aquí de forma segura.
        """
        self.ensure_one()
        _logger.warning(
            "[BESTPAY BASE] No hay ningún procesador instalado para el proveedor: %s", 
            self.provider_id.code
        )
        # Devolvemos un diccionario vacío o un mensaje de error para que la API lo maneje
        return {
            "error": _("El proveedor de pago %s no está soportado en este momento.") % self.provider_id.code
        }
    # =========================================================================
    # 🔔 UTILIDAD DE ENVÍO DE WEBHOOKS CIFRADOS (Core BestPay)
    # =========================================================================
    def _bestpay_send_encrypted_webhook(self, payload_dict, partner=None):
        """
        Método utilitario para enviar un webhook cifrado con AES-256-GCM.
        
        Args:
            payload_dict (dict): Los datos a enviar al tercero.
            partner (res.partner, opcional): El partner destino. Si no se pasa, 
                     se usa self.bestpay_client_id o self.partner_id.
        
        Returns:
            dict: {'success': bool, 'status_code': int, 'response': str}
        """
        self.ensure_one()
        import requests
        
        target_partner = partner or self.bestpay_client_id or self.partner_id
        
        if not target_partner or not getattr(target_partner, 'webhook_url_3ro', False):
            _logger.warning("[BESTPAY WEBHOOK] TX %s: Sin URL de webhook configurada.", self.id)
            return {'success': False, 'status_code': None, 'response': 'Sin URL configurada'}

        encryption_key = getattr(target_partner, 'bestpay_encryption_key', False)
        event_id = getattr(self, 'bestpay_webhook_event_id', False) or f"evt_{secrets.token_urlsafe(24)}"

        # ==========================================
        # CIFRADO DEL BODY (AES-256-GCM)
        # ==========================================
        if encryption_key:
            from ..lib.crypto_utils import encrypt_payload
            try:
                encrypted_data = encrypt_payload(payload_dict, encryption_key, key_id="v1")
                body_to_send = json.dumps(encrypted_data, ensure_ascii=False)
                headers = {
                    'Content-Type': 'application/json; charset=utf-8',
                    'X-BestPay-Encrypted': 'true',
                    'X-BestPay-Event-ID': event_id,
                    'User-Agent': 'BestPay-Webhook/1.0',
                }
                _logger.info("[BESTPAY WEBHOOK] TX %s: Body CIFRADO con AES-256-GCM.", self.id)
            except Exception as e:
                _logger.error("[BESTPAY WEBHOOK] TX %s: Fallo al cifrar: %s", self.id, str(e))
                return {'success': False, 'status_code': None, 'response': f'Error de cifrado: {str(e)}'}
        else:
            # Nunca se envía una notificación sin cifrar: se corta y se reporta.
            _logger.error(
                "[BESTPAY WEBHOOK] TX %s: cliente sin clave de cifrado configurada. "
                "No se envía la notificación.", self.id
            )
            return {
                'success': False,
                'status_code': None,
                'response': 'Cliente sin clave de cifrado configurada',
            }

        # ==========================================
        # ENVÍO DE LA PETICIÓN
        # ==========================================
        try:
            _logger.info("[BESTPAY WEBHOOK] TX %s → %s", self.id, target_partner.webhook_url_3ro)
            response = requests.post(
                target_partner.webhook_url_3ro,
                data=body_to_send,
                headers=headers,
                timeout=10,
            )
            
            success = 200 <= response.status_code < 300
            _logger.info("[BESTPAY WEBHOOK] TX %s: Respuesta HTTP %s (Éxito: %s)", self.id, response.status_code, success)
            
            return {
                'success': success,
                'status_code': response.status_code,
                'response': response.text[:1000]
            }

        except requests.exceptions.Timeout:
            _logger.error("[BESTPAY WEBHOOK] TX %s: Timeout.", self.id)
            return {'success': False, 'status_code': None, 'response': 'Timeout (10s)'}
        except requests.exceptions.ConnectionError as e:
            _logger.error("[BESTPAY WEBHOOK] TX %s: Error de conexión: %s", self.id, str(e))
            return {'success': False, 'status_code': None, 'response': f'Error de conexión: {str(e)}'}
        except Exception as e:
            _logger.exception("[BESTPAY WEBHOOK] TX %s: Error inesperado.", self.id)
            return {'success': False, 'status_code': None, 'response': f'Error inesperado: {str(e)}'}

    @api.model
    def _cron_expire_pending_transactions(self, hours=None):
        """Cron proactivo para pasar a 'no_pagado' las transacciones vencidas sin pago.

        Incluye 'draft' y 'pending': las transacciones de BestPay nacen en
        'draft' y pasan a 'pending' al emitir el link. Así no queda ningún
        link vivo si algo falla entre la creación y la emisión.
        """
        hours = self.BESTPAY_LINK_EXPIRATION_HOURS if hours is None else hours
        try:
            now = fields.Datetime.now()
            limit_date = now - timedelta(hours=hours)
            domain = [
                ('state', 'in', ('draft', 'pending')),
                ('create_date', '<', limit_date),
                # Solo transacciones emitidas por la API (tienen payload original).
                # Evita expirar registros creados por otros flujos de Odoo.
                ('payment_request_payload', '!=', False),
            ]
            txs = self.sudo().search(domain)
            count = 0
            failed = 0
            for tx in txs:
                try:
                    tx._bestpay_mark_as_unpaid(
                        reason=f'Expirado por cron: link vencido después de {hours}h sin completar el pago.',
                        hours=hours,
                    )
                    count += 1
                except Exception as e:
                    failed += 1
                    _logger.error("[BESTPAY CRON][EXPIRE] Error expirando tx %s: %s", tx.id, e)
                    log_business_error(
                        self.env,
                        '_cron_expire_pending_transactions',
                        input_data={'tx': tx.reference},
                        output_data='Error expirando la TX %s: %s' % (
                            tx.reference, e),
                        exc=e,
                        is_error=False,
                        meta={'tx': tx.reference},
                    )
            _logger.info("[BESTPAY CRON][EXPIRE] %s transacciones pasadas a no_pagado (>%sh)", count, hours)

            # Un solo aviso por barrido: los fallos individuales ya quedaron
            # registrados arriba, sin despertar a nadie uno por uno.
            if failed:
                log_business_error(
                    self.env,
                    '_cron_expire_pending_transactions',
                    input_data={'hours': hours},
                    output_data=(
                        'El cron de expiración falló en %s de %s transacciones '
                        'revisadas.' % (failed, count + failed)
                    ),
                    is_error=True,
                    error_type='CronExpireFailures',
                    dedupe_key='bestpay_cron_expire_failures',
                    dedupe_minutes=60,
                    meta={'cron': 'expirar links', 'fallidas': failed},
                )
            return count
        except Exception as e:
            _logger.error("[BESTPAY CRON][EXPIRE] Error general: %s", e)
            log_business_error(
                self.env,
                '_cron_expire_pending_transactions',
                output_data='Error general en el cron de expiración: %s' % e,
                exc=e,
                is_error=True,
                dedupe_key='bestpay_cron_expire_general',
                dedupe_minutes=30,
                meta={'cron': 'expirar links'},
            )
            return 0