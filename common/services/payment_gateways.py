"""Payment scopes, provider field definitions and encrypted configuration."""
import json
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from rest_framework.exceptions import ValidationError

from accounting.models import FinancialAccount
from common.models import PaymentGateway, PaymentScope
from warehouse.scope import scoped_queryset


VIEW_GATEWAYS = ('common.view_paymentgateway',)
CHANGE_GATEWAYS = (*VIEW_GATEWAYS, 'common.change_paymentgateway')
VIEW_SCOPES = ('common.view_paymentscope',)
ADD_SCOPE = (*VIEW_SCOPES, 'common.add_paymentscope')
CHANGE_SCOPE = (*VIEW_SCOPES, 'common.change_paymentscope')
POS_SCOPE = 'pos'
SUPPORTED_SCOPES = {POS_SCOPE: 'POS'}
LOOPBACK_HOSTS = {'localhost', '127.0.0.1', '::1'}
PROVIDERS = {
    'paypal': ('PayPal', ('client_id', 'client_secret')),
    'stripe': ('Stripe', ('public_key', 'private_key')),
    'razorpay': ('Razorpay', ('key', 'secret')),
    'paystack': ('Paystack', ('public_key', 'secret_key')),
    'mollie': ('Mollie', ('api_key',)),
    'xendit': ('Xendit', ('secret_key', 'callback_token')),
    'bkash': ('bKash', ('app_key', 'app_secret', 'username', 'password')),
    'sslcommerz': ('SSLCommerz', ('appkey', 'appsecret')),
    'mpesa': ('M-Pesa', ('consumer_key', 'consumer_secret')),
    'pesapal': ('Pesapal', ('consumer_key', 'consumer_secret')),
}
MODE_PROVIDERS = {'bkash', 'pesapal', 'sslcommerz'}
IMPLEMENTED_PROVIDERS = {'sslcommerz'}
FIELD_LABELS = {'appkey': 'Store ID', 'appsecret': 'Store Password'}


def credential_cipher():
    try:
        return MultiFernet([Fernet(key) for key in settings.PAYMENT_GATEWAY_KEYS])
    except (ValueError, TypeError):
        raise ValidationError('Set a valid PAYMENT_GATEWAY_KEYS value before saving or using credentials.') from None


def encrypt_credentials(fields):
    return credential_cipher().encrypt(json.dumps(fields).encode()).decode()


def decrypt_credentials(token):
    if not token:
        return {}
    try:
        return json.loads(credential_cipher().decrypt(token.encode()))
    except (InvalidToken, ValueError, TypeError):
        raise ValidationError('The saved gateway credentials could not be decrypted.') from None


def checkout_credentials(gateway):
    token = gateway.credentials.get(gateway.mode, {}).get('token')
    credentials = decrypt_credentials(token) if isinstance(token, str) else {}
    if not isinstance(credentials, dict) or any(
            not isinstance(credentials.get(field), str) or not credentials[field].strip()
            for field in PROVIDERS[gateway.pk][1]):
        raise ValidationError({'provider': 'Save all required gateway credentials for the selected mode.'})
    return credentials


def clearing_accounts():
    return FinancialAccount.objects.filter(is_active=True, currency=settings.INVENTORY_BASE_CURRENCY,
                                           type__in=('bank', 'mobile_banking'))


def gateway_settings():
    saved = {row.pk: row for row in PaymentGateway.objects.prefetch_related('scopes')}
    rows = []
    for code, (name, fields) in PROVIDERS.items():
        gateway = saved.get(code)
        mode = gateway.mode if gateway else PaymentGateway.Mode.SANDBOX
        configured = gateway.credentials if gateway else {}
        rows.append({
            'provider': code, 'name': name, 'mode': mode, 'has_mode': code in MODE_PROVIDERS,
            'implemented': code in IMPLEMENTED_PROVIDERS,
            'scopes': [scope.pk for scope in gateway.scopes.all()] if gateway else [],
            'clearing_account': gateway.clearing_account_id if gateway else None,
            'fields': [{'key': key, 'label': FIELD_LABELS.get(key, key.replace('_', ' ').title()),
                        'configured_modes': [environment for environment, profile in configured.items()
                                             if key in profile['fields']]} for key in fields],
        })
    return {'gateways': rows,
            'scopes': list(PaymentScope.objects.values('code', 'name', 'is_active')),
            'clearing_accounts': list(clearing_accounts().values('id', 'name'))}


@transaction.atomic
def save_gateways(actor, entries):
    from audit_log.services.services import record_activity

    # First write serializes batch updates on SQLite as well as on row-locking engines.
    PaymentGateway.objects.update(mode=F('mode'))
    current = {gateway.pk: gateway for gateway in PaymentGateway.objects.select_for_update()}
    scopes = {scope.pk: scope for scope in PaymentScope.objects.select_for_update()}
    changes, errors = [], {}
    for entry in entries:
        code, mode = entry['provider'], entry['mode']
        gateway = current.get(code) or PaymentGateway(provider=code)
        scope_ids = set(entry['scopes'])
        if scope_ids - scopes.keys():
            errors[code] = 'Choose existing payment scopes.'
            continue
        allowed = set(PROVIDERS[code][1])
        replacements = {key: value for key, value in entry['credentials'].items() if value}
        if set(entry['credentials']) - allowed:
            errors[code] = 'Unexpected credential field.'
            continue
        profile = gateway.credentials.get(mode, {})
        fields = set(profile.get('fields', ())) | replacements.keys()
        if scope_ids and allowed - fields:
            errors[code] = f'Enter the required credentials for {mode}: {", ".join(sorted(allowed - fields))}.'
            continue
        account = entry['clearing_account']
        if account and not clearing_accounts().filter(pk=account).exists():
            errors[code] = 'Choose an active clearing account in the base currency.'
            continue
        if code in IMPLEMENTED_PROVIDERS and scope_ids and not account:
            errors[code] = 'Choose a clearing account for this gateway.'
            continue
        if replacements:
            previous = decrypt_credentials(profile.get('token'))
            values = {**previous, **replacements}
            if code == 'sslcommerz' and (any(len(value) > 30 for value in values.values())
                                        or (mode == 'live' and values.get('appkey', '').lower() == 'testbox')):
                errors[code] = 'Enter valid Store ID and Store Password values for this environment.'
                continue
            gateway.credentials[mode] = {'token': encrypt_credentials(values), 'fields': sorted(values)}
        gateway.mode = mode
        gateway.clearing_account_id = account
        changes.append((gateway, scope_ids))
    if errors:
        raise ValidationError(errors)
    for gateway, scope_ids in changes:
        if gateway.pk in current:
            old = PaymentGateway.objects.get(pk=gateway.pk)
            if (old.mode == gateway.mode and old.clearing_account_id == gateway.clearing_account_id
                    and old.credentials == gateway.credentials and set(old.scopes.values_list('pk', flat=True)) == scope_ids):
                continue
        gateway.save()
        gateway.scopes.set(scope_ids)
        record_activity(gateway, 'updated', actor=actor)


@transaction.atomic
def save_scope(actor, data, *, code=None):
    from audit_log.services.services import record_activity

    if code is None:
        scope, created = PaymentScope.objects.get_or_create(code=data['code'], defaults=data)
        if not created:
            raise ValidationError({'code': 'This payment scope already exists.'})
    else:
        PaymentScope.objects.filter(pk=code).update(is_active=F('is_active'))
        scope = PaymentScope.objects.select_for_update().get(pk=code)
        for field, value in data.items():
            setattr(scope, field, value)
        scope.save(update_fields=list(data))
    record_activity(scope, 'created' if code is None else 'updated', actor=actor)
    return scope


def callback_origin():
    origin = settings.PAYMENT_CALLBACK_ORIGIN
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        return ''
    if (not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username is not None
            or parsed.password is not None or port == 0):
        return ''
    if parsed.scheme == 'https':
        return origin
    if (parsed.scheme == 'http' and parsed.hostname in LOOPBACK_HOSTS
            and settings.DEBUG and settings.PAYMENT_SANDBOX_ENABLED and not settings.PAYMENT_LIVE_WAREHOUSE):
        return origin
    return ''


def checkout_modes(warehouse_id):
    if settings.PAYMENT_SANDBOX_ENABLED and not settings.PAYMENT_LIVE_WAREHOUSE:
        return (PaymentGateway.Mode.SANDBOX,)
    if str(warehouse_id) == settings.PAYMENT_LIVE_WAREHOUSE and not settings.PAYMENT_SANDBOX_ENABLED:
        return (PaymentGateway.Mode.LIVE,)
    return ()


def checkout_environment_issue(warehouse_id):
    if settings.INVENTORY_BASE_CURRENCY != 'BDT':
        return 'Online payments currently require BDT as the base currency.'
    if not settings.PAYMENT_GATEWAY_KEYS:
        return 'Set PAYMENT_GATEWAY_KEYS in the CRM server settings.'
    if not checkout_modes(warehouse_id):
        return 'Online payments are disabled for this warehouse. Enable the sandbox or the live warehouse in the server settings.'
    if not callback_origin():
        return 'Set PAYMENT_CALLBACK_ORIGIN to an HTTPS callback URL, or a local HTTP origin for the development sandbox.'
    return ''


def assigned_checkout_gateways(scope):
    return PaymentGateway.objects.filter(
        provider__in=IMPLEMENTED_PROVIDERS, scopes__pk=scope, scopes__is_active=True,
    )


def checkout_gateways(scope, warehouse_id, access):
    if checkout_environment_issue(warehouse_id):
        return PaymentGateway.objects.none()
    accounts = scoped_queryset(clearing_accounts(), access).filter(Q(warehouse_id=warehouse_id) | Q(warehouse__isnull=True))
    return assigned_checkout_gateways(scope).filter(mode__in=checkout_modes(warehouse_id), clearing_account__in=accounts)


def pos_gateway_unavailable_reason(warehouse_id):
    if not PaymentScope.objects.filter(pk=POS_SCOPE, is_active=True).exists():
        return 'Enable POS in Settings → Payment scopes.'
    gateways = assigned_checkout_gateways(POS_SCOPE)
    if not gateways.exists():
        return 'Assign SSLCommerz to POS in Settings → Payment gateways.'
    if issue := checkout_environment_issue(warehouse_id):
        return issue
    if not gateways.filter(mode__in=checkout_modes(warehouse_id)).exists():
        return 'Select the gateway mode enabled for this warehouse in Settings → Payment gateways.'
    return 'Choose an active clearing account accessible to this warehouse in Settings → Payment gateways.'


def pos_gateway_options(warehouse_id, access):
    candidates = list(checkout_gateways(POS_SCOPE, warehouse_id, access))
    if not candidates:
        return [], pos_gateway_unavailable_reason(warehouse_id)
    available = []
    for gateway in candidates:
        try:
            checkout_credentials(gateway)
        except ValidationError:
            continue
        available.append(gateway)
    return available, '' if available else 'Check the saved gateway credentials and encryption key for the selected mode.'
