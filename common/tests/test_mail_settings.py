from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.mail.backends.smtp import EmailBackend
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from account.services.emails import send_mail as account_send_mail
from audit_log.models import AuditLog
from audit_log.services.services import AuditLogSerializer, audit_log_queryset, visible_logs
from common.models import MailSetting
from common.services.mail_settings import (
    build_mailer_connection, decrypt_mail_password, encrypt_mail_password, send_mail as common_send_mail,
)


User = get_user_model()


class FormInputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('input', 'select') and attrs.get('name'):
            self.fields[attrs['name']] = attrs


class MailSettingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(username='mail-root', email='root@example.com')
        cls.manager = User.objects.create_user(username='mail-manager', email='manager@example.com')
        cls.viewer = User.objects.create_user(username='mail-viewer', email='viewer@example.com')
        cls.employee = User.objects.create_user(username='mail-employee', email='employee@example.com')

        permissions = Permission.objects.filter(content_type__app_label='common', content_type__model='mailsetting')
        cls.manager_role = Group.objects.create(name='Mail managers')
        cls.manager_role.permissions.set(permissions)
        cls.manager.groups.add(cls.manager_role)

        cls.viewer_role = Group.objects.create(name='Mail viewers')
        cls.viewer_role.permissions.set(permissions.filter(codename='view_mailsetting'))
        cls.viewer.groups.add(cls.viewer_role)

    def setUp(self):
        self.page_url = reverse('common_pages:mail-settings')
        self.api_url = reverse('common:mail-settings')
        self.client = APIClient(enforce_csrf_checks=True)

    def sign_in(self, user):
        self.client.force_login(user)
        token = self.client.get(reverse('account:login')).data['csrfToken']
        self.client.credentials(HTTP_X_CSRFTOKEN=token)

    def valid_payload(self, **overrides):
        return {
            'mail_driver': 'smtp',
            'mail_host': 'smtp.gmail.com',
            'mail_port': 587,
            'mail_address': 'noreply@example.com',
            'mail_from_name': 'eManager ERP',
            'username': 'noreply@example.com',
            'password': 'app-password-secret',
            'encryption': 'tls',
            **overrides,
        }

    def test_permissions_sidebar_submenu_and_csrf_protection(self):
        self.assertRedirects(self.client.get(self.page_url), reverse('account_pages:login'))
        self.assertEqual(self.client.get(self.api_url).status_code, 403)

        self.sign_in(self.employee)
        self.assertEqual(self.client.get(self.page_url).status_code, 403)
        self.assertEqual(self.client.get(self.api_url).status_code, 403)
        dashboard = self.client.get(reverse('dashboard'))
        self.assertNotContains(dashboard, f'href="{self.page_url}"')
        self.assertNotContains(dashboard, 'data-settings-toggle')

        self.sign_in(self.viewer)
        viewer_dashboard = self.client.get(reverse('dashboard'))
        self.assertContains(viewer_dashboard, 'data-settings-toggle')
        self.assertContains(viewer_dashboard, f'href="{self.page_url}"')
        self.assertContains(viewer_dashboard, 'Email settings')
        self.assertContains(viewer_dashboard, '<p class="sidebar-label">Communications</p>', html=True)

        page = self.client.get(self.page_url)
        self.assertEqual(page.status_code, 200)
        self.assertIn('no-store', page['Cache-Control'])
        self.assertContains(page, 'aria-controls="settings-submenu" aria-expanded="true"')
        self.assertContains(page, 'aria-current="page">Email settings')
        self.assertContains(page, f'data-api-url="{self.api_url}"')
        self.assertContains(page, 'data-can-change="no"')
        self.assertNotContains(page, 'data-mail-submit')

        inputs = FormInputs(page.content.decode()).fields
        self.assertEqual(
            set(inputs) - {'csrfmiddlewaretoken'},
            {'mail_host', 'mail_port', 'mail_address', 'mail_from_name', 'username', 'password', 'encryption'},
        )
        self.assertContains(page, 'id="mail-transport" type="text" class="form-input" value="SMTP" readonly')

        initial = self.client.get(self.api_url)
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.data['is_configured'], False)
        self.assertEqual(initial.data['has_password'], False)
        self.assertEqual(initial.data['mail_driver'], 'smtp')
        self.assertEqual(initial.data['encryption'], 'tls')

        for method in ('post', 'put', 'patch'):
            self.assertEqual(getattr(self.client, method)(self.api_url, self.valid_payload(), format='json').status_code, 403)

        self.sign_in(self.manager)
        manager_page = self.client.get(self.page_url)
        self.assertContains(manager_page, 'data-can-change="yes"')
        self.assertContains(manager_page, 'data-mail-submit')

        self.client.credentials()
        self.assertEqual(self.client.post(self.api_url, self.valid_payload(), format='json').status_code, 403)

    def test_validation_rules_reject_invalid_and_missing_inputs(self):
        self.sign_in(self.manager)
        missing = self.client.post(self.api_url, {}, format='json')
        self.assertEqual(missing.status_code, 400)
        for field in ('mail_host', 'mail_port', 'mail_address', 'mail_from_name', 'username', 'encryption'):
            self.assertIn(field, missing.data['errors'])

        no_password = self.client.post(self.api_url, self.valid_payload(password=''), format='json')
        self.assertEqual(no_password.status_code, 400)
        self.assertIn('password', no_password.data['errors'])

        for driver in ('sendmail', 'mailgun', 'ses', 'postmark'):
            with self.subTest(driver=driver):
                response = self.client.post(self.api_url, self.valid_payload(mail_driver=driver), format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('mail_driver', response.data['errors'])

        invalid_cases = [
            {'mail_host': 'http://smtp.gmail.com'},
            {'mail_host': 'bad host name'},
            {'mail_host': '999.999.999.999'},
            {'mail_port': 0},
            {'mail_port': 65536},
            {'mail_port': 'not-a-port'},
            {'mail_address': 'not-an-email'},
            {'mail_from_name': '   '},
            {'mail_from_name': 'Header\r\nInjection'},
            {'username': 'user\nname'},
            {'password': '   '},
            {'encryption': 'starttls'},
        ]
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                response = self.client.post(self.api_url, self.valid_payload(**overrides), format='json')
                self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(MailSetting.objects.exists())

    def test_save_encrypts_password_preserves_on_blank_update_and_logs_audit_without_secrets(self):
        self.sign_in(self.manager)
        payload = self.valid_payload()
        payload.pop('mail_driver')
        created = self.client.post(self.api_url, payload, format='json')
        self.assertEqual(created.status_code, 200, created.data)
        self.assertTrue(created.data['is_configured'])
        self.assertTrue(created.data['has_password'])
        self.assertNotIn('password', created.data)
        self.assertNotContains(created, 'app-password-secret')

        record = MailSetting.objects.get(pk=1)
        self.assertEqual(record.mail_driver, MailSetting.Driver.SMTP)
        self.assertTrue(record.password.startswith('aes256gcm:'))
        self.assertNotIn('app-password-secret', record.password)
        self.assertEqual(decrypt_mail_password(record.password), 'app-password-secret')
        self.assertEqual(record.create_by, self.manager.username)
        self.assertEqual(record.modified_by, self.manager.username)

        fetched = self.client.get(self.api_url)
        self.assertEqual(fetched.status_code, 200)
        self.assertNotIn('password', fetched.data)
        self.assertNotContains(fetched, 'app-password-secret')
        self.assertEqual(fetched.data['mail_host'], 'smtp.gmail.com')

        # Updating without re-entering password retains the encrypted secret.
        updated_payload = self.valid_payload(mail_host='192.168.1.25', mail_port=465, encryption='ssl')
        updated_payload.pop('password')
        updated = self.client.put(self.api_url, updated_payload, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        record.refresh_from_db()
        self.assertEqual(record.mail_host, '192.168.1.25')
        self.assertEqual(record.mail_port, 465)
        self.assertEqual(record.encryption, 'ssl')
        self.assertEqual(decrypt_mail_password(record.password), 'app-password-secret')

        # Partial PATCH with a new password replaces it.
        patched = self.client.patch(
            self.api_url,
            {'mail_from_name': 'eManager Billing', 'password': 'new-secret-value'},
            format='json',
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        record.refresh_from_db()
        self.assertEqual(record.mail_from_name, 'eManager Billing')
        self.assertEqual(decrypt_mail_password(record.password), 'new-secret-value')

        events = AuditLog.objects.filter(resource='common.mailsetting').order_by('pk')
        self.assertEqual(list(events.values_list('action', 'actor', 'reference')), [
            ('created', self.manager.username, 'noreply@example.com'),
            ('updated', self.manager.username, 'noreply@example.com'),
            ('updated', self.manager.username, 'noreply@example.com'),
        ])
        serialized = AuditLogSerializer(audit_log_queryset().filter(resource='common.mailsetting').order_by('pk').last()).data
        self.assertEqual(serialized['domain_label'], 'System')
        self.assertNotIn('secret', str(serialized))
        self.assertEqual(visible_logs(AuditLog.objects.filter(resource='common.mailsetting'), self.employee).count(), 0)
        self.assertEqual(visible_logs(AuditLog.objects.filter(resource='common.mailsetting'), self.viewer).count(), 3)

    def test_tampered_encrypted_password_raises_validation_error(self):
        token = encrypt_mail_password('secret')
        tampered = token[:-4] + ('AAAA' if not token.endswith('AAAA') else 'BBBB')
        with self.assertRaises(ValidationError):
            decrypt_mail_password(tampered)
        with self.assertRaises(ValidationError):
            decrypt_mail_password('plaintext-not-encrypted')

    @override_settings(
        MAILERS={
            'default': {
                'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
                'OPTIONS': {
                    'host': 'smtp.env.example.com',
                    'port': 465,
                    'username': 'env-user@example.com',
                    'password': 'env-password',
                    'use_ssl': True,
                    'use_tls': False,
                    'timeout': 10,
                },
            },
        },
        DEFAULT_FROM_EMAIL='env-user@example.com',
        MAIL_TIMEOUT=15,
    )
    def test_runtime_mailer_uses_db_settings_and_falls_back_to_env_when_unconfigured(self):
        # Unconfigured DB falls back to .env / MAILERS['default'] configuration.
        connection, from_email = build_mailer_connection()
        self.assertIsInstance(connection, EmailBackend)
        self.assertEqual(connection.host, 'smtp.env.example.com')
        self.assertEqual(connection.port, 465)
        self.assertEqual(connection.username, 'env-user@example.com')
        self.assertEqual(connection.password, 'env-password')
        self.assertTrue(connection.use_ssl)
        self.assertFalse(connection.use_tls)
        self.assertEqual(from_email, 'env-user@example.com')
        with patch.object(EmailBackend, 'send_messages', return_value=1) as env_send:
            self.assertEqual(common_send_mail('to@example.com', 'Env Fallback', 'Body'), 1)
        env_send.assert_called_once()
        self.assertEqual(env_send.call_args.args[0][0].from_email, 'env-user@example.com')

        self.sign_in(self.superuser)
        for encryption, port, expected_tls, expected_ssl in [
            ('tls', 587, True, False),
            ('ssl', 465, False, True),
            ('null', 25, False, False),
        ]:
            with self.subTest(encryption=encryption, port=port):
                resp = self.client.post(
                    self.api_url,
                    self.valid_payload(
                        mail_driver='smtp',
                        mail_host='smtp.example.org',
                        mail_port=port,
                        mail_address='mailer@example.org',
                        mail_from_name='eManager Mailer',
                        username='smtp-user',
                        password='smtp-password',
                        encryption=encryption,
                    ),
                    format='json',
                )
                self.assertEqual(resp.status_code, 200, resp.data)
                backend, sender = build_mailer_connection()
                self.assertIsInstance(backend, EmailBackend)
                self.assertEqual(backend.host, 'smtp.example.org')
                self.assertEqual(backend.port, port)
                self.assertEqual(backend.username, 'smtp-user')
                self.assertEqual(backend.password, 'smtp-password')
                self.assertEqual(backend.use_tls, expected_tls)
                self.assertEqual(backend.use_ssl, expected_ssl)
                self.assertEqual(backend.timeout, 15)
                self.assertEqual(sender, 'eManager Mailer <mailer@example.org>')

        with patch.object(EmailBackend, 'send_messages', return_value=1) as send_messages:
            sent = account_send_mail('user@example.com', 'OTP Code', 'Your code: A1B2C3')
        self.assertEqual(sent, 1)
        send_messages.assert_called_once()
        dispatched = send_messages.call_args.args[0][0]
        self.assertEqual(dispatched.from_email, 'eManager Mailer <mailer@example.org>')
        self.assertEqual(dispatched.to, ['user@example.com'])

    def test_django_admin_displays_mail_setting_read_only_without_password(self):
        self.sign_in(self.superuser)
        self.client.post(self.api_url, self.valid_payload(), format='json')
        changelist = self.client.get(reverse('admin:common_mailsetting_changelist'))
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, 'noreply@example.com')
        self.assertNotContains(changelist, 'app-password-secret')
        detail = self.client.get(reverse('admin:common_mailsetting_change', args=[1]))
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, 'app-password-secret')
        self.assertEqual(self.client.get(reverse('admin:common_mailsetting_add')).status_code, 403)
