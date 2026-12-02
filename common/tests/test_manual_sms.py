from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from common.models import SmsDispatch, SmsDispatchRecipient, SmsGatewaySetting, SmsTemplate
from common.services.sms_dispatch import process_queued_sms
from common.services.sms_gateways import SMSGatewayError, encrypt_sms_credentials
from people.models import Party


class ManualSmsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(username='sms-admin')
        cls.sender = get_user_model().objects.create_user(username='sms-sender')
        cls.sender.user_permissions.add(Permission.objects.get(
            content_type__app_label='common', codename='add_smsdispatch',
        ))

    def setUp(self):
        self.client.force_login(self.admin)
        self.compose = reverse('common_pages:create-sms')
        self.lookup = reverse('common_pages:sms-customer-search')
        self.templates = reverse('common_pages:sms-templates')

    def save_template(self, route, *, name, content, args=(), **defaults):
        return self.client.post(reverse(f'common_pages:{route}', args=args), {
            'name': name, 'content': content, **defaults,
        })

    def gateway(self, is_default=True):
        return SmsGatewaySetting.objects.create(
            provider='bdbulksms', is_default=is_default,
            credentials=encrypt_sms_credentials({'token': 'test-token'}),
        )

    def draft(self, **changes):
        return {
            'request_id': str(uuid4()),
            'recipients': '01700000000, +8801700000000',
            'message': 'Your order is ready.',
            **changes,
        }

    def test_templates_have_independent_defaults_and_only_fill_a_draft(self):
        first = self.save_template('add-sms-template', name='Original', content='Your order is ready.',
                                   default_sales='on', default_ecommerce='on')
        self.assertRedirects(first, self.templates)
        second = self.save_template('add-sms-template', name='New sales template', content='Thank you for your order.',
                                    default_sales='on')
        self.assertRedirects(second, self.templates)
        original = SmsTemplate.objects.get(name='Original')
        self.assertFalse(original.default_sales)
        self.assertTrue(original.default_ecommerce)
        self.assertTrue(SmsTemplate.objects.get(name='New sales template').default_sales)

        page = self.client.get(self.compose)
        self.assertContains(page, 'id="sms-template-data"')
        self.assertContains(page, 'Thank you for your order.')
        self.assertFalse(SmsDispatch.objects.exists())

        edited = self.save_template('edit-sms-template', args=(original.pk,), name='Online orders',
                                    content='Your order is online.', default_ecommerce='on')
        self.assertRedirects(edited, self.templates)
        self.assertEqual(self.client.get(reverse('common_pages:delete-sms-template', args=[original.pk])).status_code, 405)
        self.assertRedirects(self.client.post(reverse('common_pages:delete-sms-template', args=[original.pk])),
                             self.templates)
        self.assertFalse(SmsTemplate.objects.filter(pk=original.pk).exists())

    def test_queue_rejects_invalid_numbers_and_missing_gateway(self):
        response = self.client.post(self.compose, self.draft(recipients='not a phone'))
        self.assertContains(response, 'Number 1.')
        response = self.client.post(self.compose, self.draft())
        self.assertContains(response, 'Configure a default SMS gateway before sending.')
        self.assertFalse(SmsDispatch.objects.exists())

    def test_queue_normalizes_deduplicates_and_keeps_the_selected_gateway(self):
        gateway = self.gateway()
        draft = self.draft()
        with patch('common.services.sms_dispatch.start_sms_dispatch') as kick, self.captureOnCommitCallbacks(execute=True):
            first = self.client.post(self.compose, draft)
            repeat = self.client.post(self.compose, draft)
        dispatch = SmsDispatch.objects.get()
        self.assertEqual(first.url, repeat.url)
        self.assertRedirects(first, reverse('common_pages:sms-dispatch', args=[dispatch.pk]))
        kick.assert_called_once_with(dispatch.pk)
        self.assertEqual(list(dispatch.recipients.values_list('phone', flat=True)), ['+8801700000000'])

        gateway.is_default = False
        gateway.save(update_fields=['is_default'])
        with patch('common.services.sms_dispatch.send_sms', return_value={'log_id': None}) as send:
            self.assertEqual(process_queued_sms(), 1)
            self.assertEqual(process_queued_sms(), 0)
        send.assert_called_once_with('+8801700000000', draft['message'], purpose='manual_sms', gateway=gateway)
        self.assertContains(self.client.get(first.url), 'Accepted by gateway')
        self.assertNotContains(self.client.get(first.url), '+8801700000000')
        self.client.force_login(self.sender)
        self.assertEqual(self.client.get(first.url).status_code, 404)

    def test_worker_retries_rate_limits_and_keeps_ambiguous_results_for_review(self):
        gateway = self.gateway()
        dispatch = SmsDispatch.objects.create(requested_by=self.admin, gateway=gateway, message='Hello')
        row = SmsDispatchRecipient.objects.create(dispatch=dispatch, phone='+8801700000000')
        with patch('common.services.sms_dispatch.send_sms', side_effect=[
            SMSGatewayError('Rate limited', code='http_429'),
            SMSGatewayError('Connection failed', code='connection_error'),
        ]) as send:
            self.assertEqual(process_queued_sms(), 1)
            row.refresh_from_db()
            self.assertEqual(row.status, SmsDispatchRecipient.Status.QUEUED)
            self.assertEqual(process_queued_sms(), 0)
            SmsDispatchRecipient.objects.filter(pk=row.pk).update(available_at=timezone.now())
            self.assertEqual(process_queued_sms(), 1)
            self.assertEqual(process_queued_sms(), 0)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), (SmsDispatchRecipient.Status.UNKNOWN, 2))
        self.assertEqual(send.call_count, 2)

    def test_customer_lookup_and_template_access_require_their_own_permissions(self):
        Party.objects.create(code='ACME', name='Acme customer', phone='01700000000', is_customer=True)
        Party.objects.create(code='ACMES', name='Acme supplier', phone='01800000000', is_supplier=True)
        Party.objects.create(code='ACMED', name='Acme inactive', phone='01900000000', is_customer=True, is_active=False)
        SmsTemplate.objects.create(name='Private SMS template', content='Hello')
        self.client.force_login(self.sender)
        page = self.client.get(self.compose)
        self.assertContains(page, 'Send SMS')
        self.assertNotContains(page, 'Private SMS template')
        self.assertEqual(self.client.get(self.templates).status_code, 403)
        self.assertEqual(self.client.get(self.lookup, {'q': 'Acme'}).status_code, 403)

        self.sender.user_permissions.add(Permission.objects.get(
            content_type__app_label='people', codename='view_party',
        ))
        self.assertEqual(self.client.get(self.lookup, {'q': 'Acme'}).json(), {
            'customers': [{'name': 'Acme customer', 'code': 'ACME', 'phone': '+8801700000000'}],
        })
