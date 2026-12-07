{
    'name': 'BestPay',
    'version': '19.0.1.4.0',
    'category': 'Accounting/Payment',
    'summary': 'Módulo de integración de pagos BestPay',
    'description': 'Verificador de pagos y enlaces de pago para Steam Solutions',
    'author': 'Steam Solution',

    'depends': [
        'base',
        'payment',
    ],
    'data': [
        'data/cron_bcv.xml',
        'data/cron_expire_transactions.xml',
        'data/bestpay_menus.xml',
        'data/ir_cron_event_log.xml',
        'data/cron_expire_checkout_sessions.xml',
        'security/ir.model.access.csv',
        'views/res_partner_views.xml',
        'views/payment_transaction_views.xml',
        'views/payment_provider_views.xml',
        'views/payment_method_views.xml',
        'views/checkout_templates.xml',
        'views/res_currency_views.xml',
        # Event Log (captura de errores + notificaciones Telegram)
        'views/event_log_views.xml',
        'views/error_detail_views.xml',
        'views/event_log_settings_views.xml',
    ],

    'assets': {
        'web.assets_backend': [
            'bestpay/static/src/css/password_toggle_field.css',
            'bestpay/static/src/js/password_toggle_field.js',
            'bestpay/static/src/xml/password_toggle_field.xml',
        ],
    },

    'installable': True,
    'application': True,
    'auto_install': False,
    'license': 'LGPL-3',
}