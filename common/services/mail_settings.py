"""Database-backed mail settings, password encryption, and dynamic mailer helpers."""
import base64
import ipaddress
import logging
import os
import re
from email.utils import formataddr
from threading import Thread

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, mailers
from django.core.mail.backends.smtp import EmailBackend
from django.db import connection, transaction
from django.db.models import F
from django.utils.html import escape
from rest_framework.exceptions import ValidationError

from common.models import MailSetting


logger = logging.getLogger(__name__)

VIEW_MAIL_SETTINGS = ('common.view_mailsetting',)
CHANGE_MAIL_SETTINGS = (*VIEW_MAIL_SETTINGS, 'common.change_mailsetting')

_PASSWORD_PREFIX = 'aes256gcm:'
_NONCE_SIZE = 12
_HOSTNAME_LABEL_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$')


def _mail_password_key():
    secret = getattr(settings, 'MAIL_ENCRYPTION_KEY', '') or settings.SECRET_KEY
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b'common.mail_setting.v1',
        info=b'mail-password',
    ).derive(secret.encode('utf-8'))


def encrypt_mail_password(raw_password):
    """Encrypt an outbound mail password at rest using AES-256-GCM."""
    if not raw_password:
        return ''
    nonce = os.urandom(_NONCE_SIZE)
    ciphertext = AESGCM(_mail_password_key()).encrypt(nonce, raw_password.encode('utf-8'), None)
    return _PASSWORD_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode('ascii')


def decrypt_mail_password(token):
    """Decrypt a stored AES-256-GCM mail password."""
    if not token:
        return ''
    if not isinstance(token, str) or not token.startswith(_PASSWORD_PREFIX):
        raise ValidationError({'password': 'Saved mail password format is invalid.'})
    try:
        payload = base64.urlsafe_b64decode(token[len(_PASSWORD_PREFIX):].encode('ascii'))
        if len(payload) <= _NONCE_SIZE:
            raise ValueError('Encrypted payload is too short.')
        nonce, ciphertext = payload[:_NONCE_SIZE], payload[_NONCE_SIZE:]
        return AESGCM(_mail_password_key()).decrypt(nonce, ciphertext, None).decode('utf-8')
    except (InvalidTag, ValueError, TypeError, UnicodeDecodeError):
        raise ValidationError({'password': 'Saved mail password could not be decrypted.'}) from None


def is_valid_mail_host(value):
    """Return True when value is a valid IP address or RFC-1123 hostname."""
    if not value or len(value) > 253 or any(char.isspace() for char in value):
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    host = value.rstrip('.') if value.endswith('.') and len(value) > 1 else value
    labels = host.split('.')
    if any(not _HOSTNAME_LABEL_RE.match(label) for label in labels):
        return False
    if len(labels) > 1 and labels[-1].isdigit():
        return False
    return True


def current_mail_setting():
    """Fetch the active MailSetting record when database access is enabled."""
    if hasattr(connection.cursor, 'wrapped'):
        return None
    return MailSetting.objects.filter(pk=1).first()


def mail_settings_payload(record=None):
    """Serialize MailSetting without exposing the encrypted or raw password."""
    if record is None:
        return {
            'is_configured': False,
            'has_password': False,
            'mail_driver': MailSetting.Driver.SMTP,
            'mail_host': '',
            'mail_port': None,
            'mail_address': '',
            'mail_from_name': '',
            'username': '',
            'encryption': MailSetting.Encryption.TLS,
            'updated_at': None,
            'modified_by': None,
        }
    return {
        'is_configured': True,
        'has_password': bool(record.password),
        'mail_driver': MailSetting.Driver.SMTP,
        'mail_host': record.mail_host,
        'mail_port': record.mail_port,
        'mail_address': record.mail_address,
        'mail_from_name': record.mail_from_name,
        'username': record.username,
        'encryption': record.encryption,
        'updated_at': record.updated_at,
        'modified_by': record.modified_by,
    }


def get_mail_settings():
    return mail_settings_payload(MailSetting.objects.filter(pk=1).first())


@transaction.atomic
def save_mail_setting(actor, data):
    """Persist validated mail settings with an encrypted password and record an audit event."""
    from audit_log.services.services import record_activity

    records = MailSetting.objects.filter(pk=1)
    # Acquire a write lock before reading the singleton, including on SQLite.
    records.update(updated_at=F('updated_at'))
    record = records.select_for_update().first()

    raw_password = data.get('password', '')
    if raw_password:
        encrypted_password = encrypt_mail_password(raw_password)
    elif record is not None and record.password:
        encrypted_password = record.password
    else:
        raise ValidationError({'password': ['This field is required.']})

    username = actor.get_username()
    fields = {
        'mail_driver': MailSetting.Driver.SMTP,
        'mail_host': data['mail_host'],
        'mail_port': data['mail_port'],
        'mail_address': data['mail_address'],
        'mail_from_name': data['mail_from_name'],
        'username': data['username'],
        'password': encrypted_password,
        'encryption': data['encryption'],
        'modified_by': username,
    }
    created = record is None
    if created:
        record = MailSetting.objects.create(id=1, create_by=username, **fields)
    else:
        for field, value in fields.items():
            setattr(record, field, value)
        record.save(update_fields=[*fields, 'updated_at'])

    record_activity(record, 'created' if created else 'updated', actor=actor)
    return record


def build_mailer_connection(record=None):
    """Build a dynamic mailer connection and formatted sender from DB settings or fallback."""
    active = record if record is not None else current_mail_setting()
    if active is None:
        return mailers.default, settings.DEFAULT_FROM_EMAIL

    password = decrypt_mail_password(active.password)
    from_email = formataddr((active.mail_from_name, active.mail_address)) if active.mail_from_name else active.mail_address
    timeout = getattr(settings, 'MAIL_TIMEOUT', 10)
    backend = EmailBackend(
        alias='default',
        host=active.mail_host,
        port=active.mail_port,
        username=active.username,
        password=password,
        use_ssl=active.encryption == MailSetting.Encryption.SSL,
        use_tls=active.encryption == MailSetting.Encryption.TLS,
        timeout=timeout,
        fail_silently=False,
    )
    return backend, from_email


def send_mail(to, subject, body):
    """Send plain-text and escaped HTML email via DB mail settings or default mailer."""
    backend, from_email = build_mailer_connection()
    recipients = [to] if isinstance(to, str) else list(to)
    message = EmailMultiAlternatives(
        subject=subject,
        body=body,
        from_email=from_email,
        to=recipients,
        connection=backend,
    )
    normalized_body = body.replace('\r\n', '\n').replace('\r', '\n')
    html_body = '<html><body>{}</body></html>'.format(
        escape(normalized_body).replace('\n', '<br>\n'),
    )
    message.attach_alternative(html_body, 'text/html')
    return message.send(fail_silently=False)


def _send_mail_in_background(to, subject, body):
    try:
        if send_mail(to, subject, body) != 1:
            logger.error('The mail backend did not accept the outbound email.')
    except Exception:
        logger.exception('Could not send the outbound email.')


def thread_send_email(to, subject, body):
    """Start a best-effort email thread; call this only after a database commit."""
    try:
        Thread(
            target=_send_mail_in_background,
            args=(to, subject, body),
            name='outbound-email',
            daemon=True,
        ).start()
    except RuntimeError:
        logger.exception('Could not start the outbound email thread.')
