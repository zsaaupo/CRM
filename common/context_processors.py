from .services.branding import VIEW_LOGO, current_logo_revision, logo_url
from .services.mail_settings import VIEW_MAIL_SETTINGS
from .services.sms_gateways import VIEW_SMS_GATEWAYS


def settings_navigation(request):
    user = request.user
    revision = current_logo_revision()
    return {
        'erp_logo_url': logo_url(revision),
        'erp_sidebar_logo_url': logo_url(revision, sidebar=True),
        'settings_access': {
            'trade_status': user.is_authenticated and user.has_perm('common.view_tradestatus'),
            'logo': user.is_authenticated and user.has_perm(VIEW_LOGO),
            'mail_settings': user.is_authenticated and user.has_perms(VIEW_MAIL_SETTINGS),
            'sms_gateways': user.is_authenticated and user.has_perms(VIEW_SMS_GATEWAYS),
            'payment_gateways': user.is_authenticated and user.has_perm('common.view_paymentgateway'),
            'payment_scopes': user.is_authenticated and user.has_perm('common.view_paymentscope'),
            'payment_review': user.is_authenticated and user.has_perm('common.view_paymentattempt'),
        },
    }
