from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from audit_log.models import AuditLog
from common.models import SmsDeliveryLog, SmsGatewaySetting
from common.services.sms_gateways import (
    SMSGatewayError,
    decrypt_sms_credentials,
    encrypt_sms_credentials,
    normalize_phone_number,
    send_sms,
)


User = get_user_model()


class SmsGatewaySettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(username='sms-root', email='root@example.com')
        cls.manager = User.objects.create_user(username='sms-manager', email='manager@example.com')
        cls.viewer = User.objects.create_user(username='sms-viewer', email='viewer@example.com')
        cls.employee = User.objects.create_user(username='sms-employee', email='employee@example.com')

        permissions = Permission.objects.filter(
            content_type__app_label='common', content_type__model='smsgatewaysetting',
        )
        manager_role = Group.objects.create(name='SMS gateway managers')
        manager_role.permissions.set(permissions)
        cls.manager.groups.add(manager_role)
        viewer_role = Group.objects.create(name='SMS gateway viewers')
        viewer_role.permissions.set(permissions.filter(codename='view_smsgatewaysetting'))
        cls.viewer.groups.add(viewer_role)

    def setUp(self):
        self.page_url = reverse('common_pages:sms-gateways')
        self.api_url = reverse('common:sms-gateways')
        self.client = APIClient()

    def sign_in(self, user):
        self.client.force_login(user)

    def valid_payload(self, provider='bdbulksms', **overrides):
        credentials = {'token': 'sms-provider-secret'} if provider == 'bdbulksms' else {
            'api_url': 'https://smpp.revesms.com:7790/sms/send',
            'api_key': 'reve-api-key',
            'secret_key': 'reve-secret-key',
            'caller_id': 'EMANAGER',
        }
        payload = {'provider': provider, 'credentials': credentials, 'is_default': True}
        payload.update(overrides)
        return payload

    def test_permissions_page_and_api_are_protected(self):
        self.assertRedirects(self.client.get(self.page_url), reverse('account_pages:login'))
        self.assertEqual(self.client.get(self.api_url).status_code, status.HTTP_403_FORBIDDEN)

        self.sign_in(self.employee)
        self.assertEqual(self.client.get(self.page_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(self.api_url).status_code, status.HTTP_403_FORBIDDEN)

        self.sign_in(self.viewer)
        page = self.client.get(self.page_url)
        self.assertEqual(page.status_code, status.HTTP_200_OK)
        self.assertContains(page, 'SMS gateways')
        self.assertContains(page, 'data-can-change="no"')
        self.assertNotContains(page, 'data-sms-submit')
        self.assertEqual(self.client.get(self.api_url).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.post(self.api_url, self.valid_payload(), format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.sign_in(self.manager)
        self.assertContains(self.client.get(self.page_url), 'data-can-change="yes"')
        saved = self.client.post(self.api_url, self.valid_payload(), format='json')
        self.assertEqual(saved.status_code, status.HTTP_200_OK, saved.data)

    def test_credentials_are_encrypted_masked_and_default_can_be_switched(self):
        self.sign_in(self.manager)
        first = self.client.post(self.api_url, self.valid_payload(), format='json')
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        self.assertNotContains(first, 'sms-provider-secret')
        self.assertNotIn('sms-provider-secret', str(first.data))
        record = SmsGatewaySetting.objects.get(provider='bdbulksms')
        self.assertTrue(record.credentials.startswith('aes256gcm:'))
        self.assertNotIn('sms-provider-secret', record.credentials)
        self.assertEqual(decrypt_sms_credentials(record.credentials), {'token': 'sms-provider-secret'})
        self.assertTrue(record.is_default)
        self.assertFalse(first.data['providers'][1]['fields'][0]['value'])
        self.assertTrue(first.data['providers'][1]['fields'][0]['has_value'])

        second_payload = {
            'provider': 'tonkra',
            'credentials': {'api_token': 'tonkra-token', 'sender_id': 'EMANAGER'},
            'is_default': True,
        }
        second = self.client.post(self.api_url, second_payload, format='json')
        self.assertEqual(second.status_code, status.HTTP_200_OK, second.data)
        self.assertEqual(SmsGatewaySetting.objects.filter(is_default=True).count(), 1)
        record.refresh_from_db()
        self.assertFalse(record.is_default)
        self.assertEqual(
            list(AuditLog.objects.filter(resource='common.smsgatewaysetting').values_list('action', flat=True)),
            ['created', 'default_removed', 'created'],
        )

    def test_invalid_credentials_and_endpoint_are_rejected(self):
        self.sign_in(self.manager)
        no_token = self.client.post(self.api_url, {
            'provider': 'bdbulksms', 'credentials': {'token': ''}, 'is_default': True,
        }, format='json')
        self.assertEqual(no_token.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('credentials.token', no_token.data['errors'])

        bad_endpoint = self.client.post(self.api_url, self.valid_payload(
            provider='revesms', credentials={
                'api_url': 'http://smpp.revesms.com/send', 'api_key': 'key',
                'secret_key': 'secret', 'caller_id': 'EMANAGER',
            },
        ), format='json')
        self.assertEqual(bad_endpoint.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('credentials.api_url', bad_endpoint.data['errors'])
        self.assertFalse(SmsGatewaySetting.objects.exists())

    def test_database_constraint_allows_only_one_default(self):
        SmsGatewaySetting.objects.create(
            provider='bdbulksms', credentials=encrypt_sms_credentials({'token': 'one'}), is_default=True,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SmsGatewaySetting.objects.create(
                provider='tonkra',
                credentials=encrypt_sms_credentials({'api_token': 'two', 'sender_id': 'sender'}),
                is_default=True,
            )


class SmsGatewayAdapterTests(TestCase):
    def test_phone_numbers_are_normalized(self):
        self.assertEqual(normalize_phone_number('01700 000000'), '+8801700000000')
        self.assertEqual(normalize_phone_number('8801700000000'), '+8801700000000')
        self.assertEqual(normalize_phone_number('+1 (415) 555-0100'), '+14155550100')

    def test_all_provider_adapters_submit_and_log_only_safe_metadata(self):
        providers = [
            ('revesms', {
                'api_url': 'https://smpp.revesms.com:7790/sms/send', 'api_key': 'key',
                'secret_key': 'secret', 'caller_id': 'EMANAGER',
            }, '{"Status":"0","Text":"ACCEPTD","Message_ID":"reve-1"}'),
            ('bdbulksms', {'token': 'bd-token'}, '[{"status":"SENT","message_id":"bd-1"}]'),
            ('tonkra', {'api_token': 'tonkra-token', 'sender_id': 'EMANAGER'},
             '{"status":"success","data":{"uid":"tonkra-1"}}'),
            ('twilio', {
                'account_sid': 'AC' + 'a' * 32, 'auth_token': 'twilio-secret', 'from_number': '+15017122661',
            }, '{"sid":"SM123","status":"queued"}'),
            ('clickatell', {'api_key': 'clickatell-key'},
             '{"data":{"message":[{"apiMessageId":"click-1"}]}}'),
        ]
        for provider, credentials, response_body in providers:
            with self.subTest(provider=provider):
                SmsGatewaySetting.objects.all().delete()
                setting = SmsGatewaySetting.objects.create(
                    provider=provider,
                    credentials=encrypt_sms_credentials(credentials),
                    is_default=True,
                )
                with patch('common.services.sms_gateways._http_request', return_value=(200, response_body)) as request:
                    result = send_sms('01700000000', 'Your code is 123456', purpose='signup_otp')
                self.assertTrue(result['accepted'])
                self.assertEqual(result['provider'], provider)
                self.assertEqual(request.call_count, 1)
                log = SmsDeliveryLog.objects.get(gateway=setting)
                self.assertEqual(log.status, SmsDeliveryLog.Status.ACCEPTED)
                self.assertEqual(log.recipient_masked, '+88••••0000')
                self.assertEqual(log.purpose, 'signup_otp')
                self.assertNotIn('123456', str(log))
                self.assertNotIn('secret', str(log))

    def test_revesms_can_use_get_for_installations_that_require_it(self):
        credentials = {
            'api_url': 'https://smpp.revesms.com:7790/sms/send', 'http_method': 'GET',
            'api_key': 'reve-key', 'secret_key': 'reve-secret', 'caller_id': 'EMANAGER',
        }
        SmsGatewaySetting.objects.create(
            provider='revesms', credentials=encrypt_sms_credentials(credentials), is_default=True,
        )
        with patch(
            'common.services.sms_gateways._http_request',
            return_value=(200, '{"Status":"0","Text":"ACCEPTD","Message_ID":"reve-get-1"}'),
        ) as request:
            send_sms('+8801700000000', 'Your code is 123456')
        request.assert_called_once()
        url = request.call_args.args[0]
        self.assertIn('apikey=reve-key', url)
        self.assertIn('secretkey=reve-secret', url)
        self.assertIsNone(request.call_args.kwargs['data'])
        self.assertEqual(request.call_args.kwargs['method'], 'GET')

    def test_provider_rejection_is_logged_and_reported(self):
        SmsGatewaySetting.objects.create(
            provider='bdbulksms', credentials=encrypt_sms_credentials({'token': 'token'}), is_default=True,
        )
        with patch('common.services.sms_gateways._http_request', return_value=(200, '[{"status":"FAILED"}]')):
            with self.assertRaises(SMSGatewayError):
                send_sms('+8801700000000', 'Your code is 123456', purpose='signup_otp')
        log = SmsDeliveryLog.objects.get()
        self.assertEqual(log.status, SmsDeliveryLog.Status.FAILED)
        self.assertNotIn('123456', str(log))
