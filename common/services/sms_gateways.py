"""Encrypted SMS gateway settings and provider adapters."""
import base64
import ipaddress
import json
import logging
import os
import re
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db import transaction
from django.db.models import F
from rest_framework.exceptions import ValidationError

from common.models import SmsDeliveryLog, SmsGatewaySetting


logger = logging.getLogger(__name__)

VIEW_SMS_GATEWAYS = ('common.view_smsgatewaysetting',)
CHANGE_SMS_GATEWAYS = (*VIEW_SMS_GATEWAYS, 'common.change_smsgatewaysetting')

_CREDENTIAL_PREFIX = 'aes256gcm:'
_NONCE_SIZE = 12
_PHONE_RE = re.compile(r'^\+[1-9][0-9]{7,14}$')

SMS_GATEWAYS = {
    'revesms': {
        'label': 'ReveSMS',
        'fields': [
            {
                'key': 'api_url', 'label': 'Send API endpoint', 'secret': False, 'required': True,
                'placeholder': 'https://…',
                'help': 'Enter the HTTPS send endpoint supplied for your REVE SMS account.',
            },
            {
                'key': 'http_method', 'label': 'HTTP method', 'secret': False, 'required': True,
                'type': 'select', 'options': ['POST', 'GET'], 'default': 'POST',
                'help': 'POST is preferred. GET sends credentials in the HTTPS query string; use it only if REVE requires it.',
            },
            {'key': 'api_key', 'label': 'API key', 'secret': True, 'required': True},
            {'key': 'secret_key', 'label': 'Secret key', 'secret': True, 'required': True},
            {'key': 'caller_id', 'label': 'Caller ID / Sender ID', 'secret': False, 'required': True},
        ],
    },
    'bdbulksms': {
        'label': 'BD Bulk SMS',
        'fields': [{'key': 'token', 'label': 'Token', 'secret': True, 'required': True}],
    },
    'tonkra': {
        'label': 'Tonkra',
        'fields': [
            {'key': 'api_token', 'label': 'API token', 'secret': True, 'required': True},
            {'key': 'sender_id', 'label': 'Sender ID', 'secret': False, 'required': True},
        ],
    },
    'twilio': {
        'label': 'Twilio',
        'fields': [
            {'key': 'account_sid', 'label': 'Account SID', 'secret': True, 'required': True},
            {'key': 'auth_token', 'label': 'Auth token', 'secret': True, 'required': True},
            {'key': 'from_number', 'label': 'Twilio number (From)', 'secret': False, 'required': True},
        ],
    },
    'clickatell': {
        'label': 'Clickatell',
        'fields': [{'key': 'api_key', 'label': 'API key', 'secret': True, 'required': True}],
    },
}


class SMSGatewayError(Exception):
    """Raised when SMS cannot be submitted to the configured provider."""

    def __init__(self, message, *, code='', log_id=None):
        super().__init__(message)
        self.code = code
        self.log_id = log_id


class _ProviderError(Exception):
    def __init__(self, message='SMS provider rejected the request.', code='provider_error'):
        self.code = str(code)[:80]
        super().__init__(message)


def normalize_phone_number(value):
    """Normalize a Bangladeshi local number or an international E.164 number."""
    number = re.sub(r'[\s().-]', '', str(value or ''))
    if number.startswith('00'):
        number = '+' + number[2:]
    elif number.startswith('01') and len(number) == 11 and number.isdigit():
        number = '+88' + number
    elif number.startswith('880') and number[1:].isdigit():
        number = '+' + number
    elif not number.startswith('+'):
        raise ValueError('Enter a phone number with its country code, such as +8801700000000.')
    if not _PHONE_RE.fullmatch(number):
        raise ValueError('Enter a valid phone number with its country code.')
    return number


def _credential_key():
    secret = getattr(settings, 'SMS_ENCRYPTION_KEY', '') or settings.SECRET_KEY
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=b'common.sms_gateway.v1', info=b'sms-gateway-credentials',
    ).derive(secret.encode('utf-8'))


def encrypt_sms_credentials(credentials):
    nonce = os.urandom(_NONCE_SIZE)
    serialized = json.dumps(credentials, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ciphertext = AESGCM(_credential_key()).encrypt(nonce, serialized, None)
    return _CREDENTIAL_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode('ascii')


def decrypt_sms_credentials(token):
    if not isinstance(token, str) or not token.startswith(_CREDENTIAL_PREFIX):
        raise ValidationError({'credentials': 'Saved SMS credentials format is invalid.'})
    try:
        payload = base64.urlsafe_b64decode(token[len(_CREDENTIAL_PREFIX):].encode('ascii'))
        if len(payload) <= _NONCE_SIZE:
            raise ValueError('Encrypted payload is too short.')
        nonce, ciphertext = payload[:_NONCE_SIZE], payload[_NONCE_SIZE:]
        credentials = json.loads(AESGCM(_credential_key()).decrypt(nonce, ciphertext, None).decode('utf-8'))
        if not isinstance(credentials, dict):
            raise ValueError('Credentials must be an object.')
        return credentials
    except (InvalidTag, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValidationError({'credentials': 'Saved SMS credentials could not be decrypted.'}) from None


def _validate_reve_endpoint(value):
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or '').lower()
        parsed.port
    except ValueError:
        raise ValidationError({'credentials': {'api_url': 'Enter a valid HTTPS send endpoint.'}}) from None
    if parsed.scheme != 'https' or not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValidationError({'credentials': {'api_url': 'Enter the HTTPS send endpoint supplied by REVE SMS.'}})
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address and (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved):
        raise ValidationError({'credentials': {'api_url': 'The endpoint must be a public HTTPS address.'}})
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.local'):
        raise ValidationError({'credentials': {'api_url': 'The endpoint must be a public HTTPS address.'}})


def _clean_and_validate_credentials(provider, submitted, existing=None):
    definition = SMS_GATEWAYS[provider]
    existing = existing or {}
    expected = {field['key'] for field in definition['fields']}
    unknown = set(submitted) - expected
    if unknown:
        raise ValidationError({'credentials': {key: 'Unknown credential field.' for key in sorted(unknown)}})

    cleaned = {}
    errors = {}
    fields = {field['key']: field for field in definition['fields']}
    for key, field in fields.items():
        raw = submitted.get(key, '')
        value = str(raw).strip() if raw is not None else ''
        if field['secret'] and not value:
            value = str(existing.get(key, '')).strip()
        elif not value and key not in submitted:
            value = str(existing.get(key) or field.get('default', '')).strip()
        if field['required'] and not value:
            errors[key] = 'This field is required.'
            continue
        cleaned[key] = value

    if errors:
        raise ValidationError({'credentials': errors})
    if provider == 'revesms':
        _validate_reve_endpoint(cleaned['api_url'])
        if cleaned['http_method'] not in {'POST', 'GET'}:
            raise ValidationError({'credentials': {'http_method': 'Choose POST or GET.'}})
    if provider == 'twilio' and not re.fullmatch(r'AC[a-fA-F0-9]{32}', cleaned['account_sid']):
        raise ValidationError({'credentials': {'account_sid': 'Enter a valid Twilio Account SID.'}})
    return cleaned


def _field_values(record):
    if record is None:
        return {}
    try:
        return decrypt_sms_credentials(record.credentials)
    except ValidationError:
        return {}


def _configured(record):
    if record is None:
        return False
    try:
        saved = decrypt_sms_credentials(record.credentials)
        _clean_and_validate_credentials(record.provider, saved)
    except ValidationError:
        return False
    return True


def configured_default_sms_gateway():
    record = SmsGatewaySetting.objects.filter(is_default=True).first()
    return record if _configured(record) else None


def sms_gateway_is_configured():
    return configured_default_sms_gateway() is not None


def get_sms_gateway_settings():
    records = {record.provider: record for record in SmsGatewaySetting.objects.all()}
    providers = []
    for provider, definition in SMS_GATEWAYS.items():
        record = records.get(provider)
        credentials = _field_values(record)
        fields = []
        for field in definition['fields']:
            value = credentials.get(field['key'], field.get('default', ''))
            fields.append({
                **field,
                'value': '' if field['secret'] else value,
                'has_value': bool(value),
            })
        providers.append({
            'id': provider,
            'label': definition['label'],
            'configured': _configured(record),
            'is_default': bool(record and record.is_default),
            'fields': fields,
        })
    default_provider = next((row['id'] for row in providers if row['is_default']), '')
    return {'providers': providers, 'default_provider': default_provider}


@transaction.atomic
def save_sms_gateway_setting(actor, data):
    from audit_log.services.services import record_activity

    provider = data['provider']
    records = SmsGatewaySetting.objects.filter(provider=provider)
    records.update(updated_at=F('updated_at'))
    record = records.select_for_update().first()
    old_credentials = _field_values(record)
    credentials = _clean_and_validate_credentials(provider, data.get('credentials', {}), old_credentials)
    was_default = bool(record and record.is_default)
    username = actor.get_username()

    if data.get('is_default'):
        prior_defaults = list(SmsGatewaySetting.objects.select_for_update().filter(is_default=True).exclude(provider=provider))
        for prior in prior_defaults:
            prior.is_default = False
            prior.modified_by = username
            prior.save(update_fields=['is_default', 'modified_by', 'updated_at'])
            record_activity(prior, 'default_removed', actor=actor)

    created = record is None
    if created:
        record = SmsGatewaySetting.objects.create(
            provider=provider,
            credentials=encrypt_sms_credentials(credentials),
            is_default=bool(data.get('is_default')),
            create_by=username,
            modified_by=username,
        )
    else:
        record.credentials = encrypt_sms_credentials(credentials)
        record.is_default = bool(data.get('is_default'))
        record.modified_by = username
        record.save(update_fields=['credentials', 'is_default', 'modified_by', 'updated_at'])

    if created or credentials != old_credentials or was_default != record.is_default:
        record_activity(record, 'created' if created else 'updated', actor=actor)
    return record


def _mask_recipient(number):
    return f'{number[:3]}••••{number[-4:]}' if len(number) > 7 else '••••'


def _log_delivery(*, setting, provider, recipient, purpose, status, provider_message_id='', provider_code='', detail=''):
    return SmsDeliveryLog.objects.create(
        gateway=setting,
        provider=provider or '',
        purpose=(purpose or 'system')[:40],
        recipient_masked=_mask_recipient(recipient),
        status=status,
        provider_message_id=str(provider_message_id or '')[:150],
        provider_code=str(provider_code or '')[:80],
        detail=str(detail or '')[:255],
    )


def _http_request(url, *, data, headers, timeout=None, method='POST'):
    request = Request(url, data=data, headers=headers, method=method)
    request_timeout = timeout or getattr(settings, 'SMS_TIMEOUT', 10)
    try:
        response = urlopen(request, timeout=request_timeout)
    except HTTPError as exc:
        raise _ProviderError('SMS provider returned an HTTP error.', f'http_{exc.code}') from None
    except (URLError, TimeoutError, OSError):
        raise _ProviderError('Could not connect to the SMS provider.', 'connection_error') from None
    try:
        status_code = getattr(response, 'status', response.getcode())
        body = response.read(128_000).decode('utf-8', errors='replace')
    finally:
        close = getattr(response, 'close', None)
        if close:
            close()
    if not 200 <= status_code < 300:
        raise _ProviderError('SMS provider returned an HTTP error.', f'http_{status_code}')
    return status_code, body


def _json_response(body):
    try:
        return json.loads(body)
    except (json.JSONDecodeError, TypeError):
        raise _ProviderError('SMS provider returned an invalid response.', 'invalid_response') from None


def _provider_result(provider, credentials, recipient, message):
    if provider == 'revesms':
        parameters = {
            'apikey': credentials['api_key'],
            'secretkey': credentials['secret_key'],
            'callerID': credentials['caller_id'],
            'toUser': recipient.lstrip('+'),
            'messageContent': message,
        }
        if credentials['http_method'] == 'GET':
            url = f"{credentials['api_url']}?{urlencode(parameters)}"
            _, body = _http_request(url, data=None, method='GET', headers={'Accept': 'application/json'})
        else:
            payload = urlencode(parameters).encode('utf-8')
            _, body = _http_request(
                credentials['api_url'], data=payload,
                headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'},
            )
        response = _json_response(body)
        if isinstance(response, list):
            response = response[0] if response else {}
        if not isinstance(response, dict):
            raise _ProviderError('REVE SMS returned an invalid response.', 'invalid_response')
        if str(response.get('Status', '')).strip() != '0':
            raise _ProviderError('REVE SMS rejected the message.', response.get('Status') or 'provider_rejected')
        return str(response.get('Message_ID') or ''), str(response.get('Status') or '0'), 'Accepted by provider.'

    if provider == 'bdbulksms':
        payload = urlencode({'token': credentials['token'], 'to': recipient, 'message': message}).encode('utf-8')
        _, body = _http_request(
            'https://api.bdbulksms.net/api.php?json', data=payload,
            headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'},
        )
        response = _json_response(body)
        first = response[0] if isinstance(response, list) and response else response
        if not isinstance(first, dict) or str(first.get('status', '')).upper() != 'SENT':
            code = first.get('status') if isinstance(first, dict) else 'provider_rejected'
            raise _ProviderError('BD Bulk SMS rejected the message.', code or 'provider_rejected')
        return str(first.get('message_id') or first.get('id') or ''), str(first.get('status') or 'SENT'), 'Accepted by provider.'

    if provider == 'tonkra':
        payload = json.dumps({
            'api_token': credentials['api_token'],
            'recipient': recipient.lstrip('+'),
            'sender_id': credentials['sender_id'],
            'type': 'plain',
            'message': message,
        }, ensure_ascii=False).encode('utf-8')
        _, body = _http_request(
            'https://sms.tonkra.com/api/http/sms/send', data=payload,
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        )
        response = _json_response(body)
        if not isinstance(response, dict):
            raise _ProviderError('Tonkra returned an invalid response.', 'invalid_response')
        if str(response.get('status', '')).lower() != 'success':
            raise _ProviderError('Tonkra rejected the message.', 'provider_rejected')
        data = response.get('data')
        message_id = data.get('uid') or data.get('id') if isinstance(data, dict) else ''
        return str(message_id or ''), 'success', 'Accepted by provider.'

    if provider == 'twilio':
        account_sid = credentials['account_sid']
        auth = base64.b64encode(f"{account_sid}:{credentials['auth_token']}".encode('utf-8')).decode('ascii')
        endpoint = f'https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json'
        payload = urlencode({'To': recipient, 'From': credentials['from_number'], 'Body': message}).encode('utf-8')
        _, body = _http_request(
            endpoint, data=payload,
            headers={'Authorization': f'Basic {auth}', 'Content-Type': 'application/x-www-form-urlencoded',
                     'Accept': 'application/json'},
        )
        response = _json_response(body)
        if not isinstance(response, dict) or not response.get('sid'):
            raise _ProviderError('Twilio returned an invalid response.', 'invalid_response')
        return str(response.get('sid') or ''), str(response.get('status') or 'accepted'), 'Accepted by provider.'

    if provider == 'clickatell':
        payload = json.dumps({'text': message, 'to': [recipient.lstrip('+')]}).encode('utf-8')
        _, body = _http_request(
            'https://api.clickatell.com/rest/message', data=payload,
            headers={'Authorization': f"Bearer {credentials['api_key']}", 'X-Version': '1',
                     'Content-Type': 'application/json', 'Accept': 'application/json'},
        )
        response = _json_response(body)
        data = response.get('data') if isinstance(response, dict) else None
        entries = data.get('message', []) if isinstance(data, dict) else []
        first = entries[0] if entries else {}
        if not isinstance(first, dict) or not entries or first.get('accepted') is False:
            raise _ProviderError('Clickatell rejected the message.', 'provider_rejected')
        message_id = first.get('apiMessageId') or first.get('messageId') or first.get('id')
        return str(message_id or ''), str(first.get('accepted') or 'accepted'), 'Accepted by provider.'

    raise _ProviderError('Unsupported SMS provider.', 'unsupported_provider')


def send_sms(to, message, *, purpose='system', gateway=None):
    """Submit one SMS through the selected or default provider and log the outcome."""
    try:
        recipient = normalize_phone_number(to)
    except ValueError as exc:
        raise SMSGatewayError(str(exc)) from exc
    if not isinstance(message, str) or not message.strip():
        raise SMSGatewayError('SMS message cannot be blank.')

    setting = gateway if gateway is not None else SmsGatewaySetting.objects.filter(is_default=True).first()
    provider = setting.provider if setting else ''
    try:
        if setting is None:
            raise _ProviderError('No default SMS gateway is configured.', 'not_configured')
        credentials = decrypt_sms_credentials(setting.credentials)
        credentials = _clean_and_validate_credentials(provider, credentials)
        message_id, code, detail = _provider_result(provider, credentials, recipient, message)
    except (ValidationError, _ProviderError) as exc:
        code = exc.code if isinstance(exc, _ProviderError) else 'invalid_credentials'
        detail = str(exc) if isinstance(exc, _ProviderError) else 'Saved SMS gateway credentials are invalid.'
        log = _log_delivery(
            setting=setting, provider=provider, recipient=recipient, purpose=purpose,
            status=SmsDeliveryLog.Status.FAILED, provider_code=code, detail=detail,
        )
        raise SMSGatewayError(
            'The SMS could not be submitted. Check the SMS gateway configuration and logs.',
            code=code, log_id=log.pk,
        ) from None
    except Exception:
        log = _log_delivery(
            setting=setting, provider=provider, recipient=recipient, purpose=purpose,
            status=SmsDeliveryLog.Status.FAILED, provider_code='internal_error',
            detail='Unexpected error while submitting the SMS.',
        )
        logger.exception('Unexpected error while submitting SMS through provider %s.', provider or 'unconfigured')
        raise SMSGatewayError('The SMS could not be submitted.', code='internal_error', log_id=log.pk) from None

    log = _log_delivery(
        setting=setting, provider=provider, recipient=recipient, purpose=purpose,
        status=SmsDeliveryLog.Status.ACCEPTED, provider_message_id=message_id,
        provider_code=code, detail=detail,
    )
    return {'accepted': True, 'provider': provider, 'provider_message_id': message_id, 'log_id': log.pk}


def _send_sms_in_background(to, message, purpose):
    try:
        send_sms(to, message, purpose=purpose)
    except SMSGatewayError as exc:
        logger.warning('Background SMS submission failed: %s', exc)


def thread_send_sms(to, message, *, purpose='system'):
    """Start best-effort SMS submission; call after the surrounding transaction commits."""
    try:
        Thread(
            target=_send_sms_in_background,
            args=(to, message, purpose),
            name='outbound-sms',
            daemon=True,
        ).start()
    except RuntimeError:
        logger.exception('Could not start the outbound SMS thread.')
