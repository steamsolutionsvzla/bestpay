{
    'name': 'BestPay - Cashea',
    'version': '19.0.1.2.0',
    'category': 'Accounting/Payment',
    'summary': 'Integración Cashea Web Checkout Direct API para BestPay',
    'author': 'Steam Solution',
    'depends': [
        'payment',
        'account_payment',
        'bestpay',
    ],
    'data': [
        'security/ir.model.access.csv',
        'data/account_payment_method_data.xml',
        'data/payment_provider_data.xml',
        'views/cashea_log_views.xml',
        'views/res_partner_views.xml',
        'views/payment_provider_views.xml',
        'views/payment_transaction_views.xml',
        'views/templates.xml',
    ],
    'external_dependencies': {
        'python': ['requests'],
    },
    'assets': {
        'web.assets_backend': [
            'bestpay_cashea/static/src/css/cashea_backend.css',
        ],
    },
    'post_init_hook': 'post_init_hook',
    'installable': True,
    'application': False,
    'auto_install': False,
    'license': 'LGPL-3',
}
