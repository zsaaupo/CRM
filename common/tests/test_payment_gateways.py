from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import ValidationError

from accounting.models import Expense, ExpenseCategory, FinancialAccount, SalesPayment
from accounting.services import complete_income_expense, post_transfer
from audit_log.models import AuditLog
from common.models import GatewayRefund, PaymentAttempt, PaymentGateway
from common.services.sslcommerz import ProviderUnavailable
from inventory.models import Product, ProductComponent, ProductType, UnitOfMeasure
from sale.models import POSTicket, SalesOrder, SalesReturn, SalesReturnItem
from sale.services import complete_return
from warehouse.models import Stock, WareHouse


@override_settings(PAYMENT_GATEWAY_KEYS=(Fernet.generate_key().decode(),),
                   PAYMENT_CALLBACK_ORIGIN='https://pos.example.com', PAYMENT_SANDBOX_ENABLED=True,
                   PAYMENT_LIVE_WAREHOUSE='')
class GatewayPaymentTests(TestCase):
    def setUp(self):
        self.cashier = get_user_model().objects.create_superuser(username='cashier')
        self.client = APIClient()
        self.client.force_login(self.cashier)
        self.warehouse = WareHouse.objects.create(name='Main', address='Main', phone='1')
        self.clearing = FinancialAccount.objects.create(name='Gateway clearing', type='bank', warehouse=self.warehouse)
        unit = UnitOfMeasure.objects.create(code='PC', name='Piece')
        product = Product.objects.create(name='Scanner', sku='POS1', currency_id='BDT', unit=unit,
                                         status_id='active', sale_price=20)
        self.stock = Stock.objects.create(warehouse=self.warehouse, product=product, quantity=1)
        self.gateway_url = reverse('common:payment-gateways')
        self.start_url = reverse('common:gateway-pos')
        self.scope_url = reverse('common:payment-scopes')
        self.cart = {'warehouse': self.warehouse.pk, 'items': [{'product': product.pk, 'quantity': '1'}]}
        self.key = uuid4()
        response = self.client.post(self.scope_url, {'code': 'pos', 'name': 'POS'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.config = {
            'provider': 'sslcommerz', 'mode': 'sandbox', 'scopes': ['pos'], 'clearing_account': self.clearing.pk,
            'credentials': {'appkey': 'test-store', 'appsecret': 'test-secret'},
        }
        response = self.client.put(self.gateway_url, {'gateways': [self.config]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def start_payload(self):
        reply = self.client.post(reverse('sale:pos-quote'), self.cart, format='json')
        self.assertEqual(reply.status_code, 200, reply.data)
        return {'key': str(self.key), 'revision': 0, 'quote': reply.data['quote'],
                'provider': 'sslcommerz', 'cart': self.cart}

    def start(self):
        session = 'https://sandbox.sslcommerz.com/pay', []
        with patch('common.services.sslcommerz.create_session', return_value=session) as provider:
            payload = self.start_payload()
            response = self.client.post(self.start_url, payload, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.client.post(self.start_url, payload, format='json').data['id'], response.data['id'])
            provider.assert_called_once()
        return PaymentAttempt.objects.get()

    def test_pos_returns_only_merchant_methods_with_safe_checkout_links(self):
        url = 'https://sandbox.sslcommerz.com/online'
        wallet = 'https://sandbox.sslcommerz.com/online?method=bkash'
        channels = [
            {'name': 'bKash', 'type': 'mobilebanking', 'gw': 'bkash', 'redirectGatewayURL': wallet},
            {'name': 'bKash duplicate', 'type': 'mobilebanking', 'gw': 'bkash', 'redirectGatewayURL': wallet},
            {'name': 'Nagad', 'type': 'mobilebanking', 'gw': 'nagad',
             'redirectGatewayURL': 'https://sandbox.sslcommerz.com/online?method=nagad'},
            {'name': 'Visa', 'type': 'visa', 'gw': 'visacard',
             'redirectGatewayURL': 'https://sandbox.sslcommerz.com/online?method=visa'},
            {'name': 'Unavailable', 'gw': 'other'},
            {'name': 'Offsite', 'gw': 'offsite', 'redirectGatewayURL': 'https://sandbox.sslcommerz.com.example/online'},
            {'name': 'Malformed', 'gw': 'malformed', 'redirectGatewayURL': 'https://[invalid'},
        ]
        with patch('common.services.sslcommerz.request_data', return_value={
            'status': 'SUCCESS', 'GatewayPageURL': url, 'desc': channels,
        }):
            result = self.client.post(self.start_url, self.start_payload(), format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['checkout_url'], url)
        methods = result.data['checkout_methods']
        self.assertEqual([(method['name'], method['group']) for method in methods],
                         [('bKash', 'Mobile banking'), ('Nagad', 'Mobile banking'), ('Visa', 'Cards')])
        self.assertEqual(methods[0]['url'], wallet)
        attempt = PaymentAttempt.objects.get()
        status_url = reverse('common:gateway-pos-attempt', args=[attempt.pk])
        self.assertEqual(self.client.get(status_url).data['checkout_methods'], methods)
        self.notice(attempt, card_type='BKash-BKash')
        completed = self.client.get(status_url).data
        self.assertEqual(completed['checkout_methods'], [])
        self.assertEqual(completed['receipt']['tenders'][0]['method'], 'SSLCommerz · BKash-BKash')

    def notice(self, attempt, **values):
        reply = {'status': 'VALID', 'risk_level': '0', 'amount': str(attempt.amount), 'currency': 'BDT',
                 'tran_id': attempt.merchant_reference, 'bank_tran_id': 'provider-001', 'store_amount': '19.50', **values}
        with patch('common.services.sslcommerz.verify', return_value=reply):
            result = APIClient().post(reverse('common:gateway-ipn', args=[attempt.pk]),
                                      {'tran_id': attempt.merchant_reference, 'val_id': 'valid-001'})
        self.assertEqual(result.status_code, 204)
        attempt.refresh_from_db()

    def test_batch_secrets_and_permissions(self):
        data = self.client.get(self.gateway_url)
        self.assertEqual(len(data.data['gateways']), 10)
        self.assertNotContains(data, 'test-secret')
        gateway = PaymentGateway.objects.get()
        self.assertNotIn('test-secret', str(gateway.credentials))
        self.assertTrue(AuditLog.objects.filter(resource='common.paymentgateway', actor='cashier').exists())
        help_url = reverse('common_pages:payment-gateways')
        self.assertContains(self.client.get(help_url), 'Payment gateways')
        denied = get_user_model().objects.create_user(username='denied')
        self.client.force_login(denied)
        self.assertEqual(self.client.get(self.gateway_url).status_code, 403)
        self.client.force_login(self.cashier)
        invalid = {'provider': 'paypal', 'scopes': ['pos']}
        changed = {**self.config, 'credentials': {'appsecret': 'changed'}}
        response = self.client.put(self.gateway_url, {'gateways': [changed, invalid]}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(PaymentGateway.objects.get().credentials, gateway.credentials)

    def test_scope_can_be_created_and_assigned_after_pos(self):
        values = {'code': 'sales-invoice', 'name': 'Sales invoices'}
        response = self.client.post(self.scope_url, values, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({scope['code'] for scope in response.data['scopes']}, {'pos', 'sales-invoice'})
        self.assertEqual(response.data['supported'], {'pos': 'POS'})
        self.assertEqual(self.client.post(self.scope_url, values, format='json').status_code, 400)
        edit_url = reverse('common:payment-scope', args=['sales-invoice'])
        self.assertEqual(self.client.patch(edit_url, {'code': 'sales'}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(edit_url, {'name': 'Invoices'}, format='json').status_code, 200)

        config = {**self.config, 'scopes': ['sales-invoice'], 'credentials': {}}
        response = self.client.put(self.gateway_url, {'gateways': [config]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(PaymentGateway.objects.get().scopes.values_list('pk', flat=True)), ['sales-invoice'])
        self.assertEqual(self.client.get(self.start_url, {'warehouse': self.warehouse.pk}).data, [])

    def test_pos_explains_when_online_payments_are_unavailable(self):
        params = {'warehouse': self.warehouse.pk, 'include_readiness': '1'}
        with self.settings(PAYMENT_CALLBACK_ORIGIN='', PAYMENT_GATEWAY_KEYS=()):
            response = self.client.get(self.start_url, params)
        self.assertEqual(response.data['gateways'], [])
        self.assertIn('PAYMENT_GATEWAY_KEYS', response.data['unavailable_reason'])

        with self.settings(PAYMENT_CALLBACK_ORIGIN=''):
            response = self.client.get(self.start_url, params)
        self.assertEqual(response.data['gateways'], [])
        self.assertIn('HTTPS callback URL', response.data['unavailable_reason'])

        with self.settings(PAYMENT_SANDBOX_ENABLED=False):
            response = self.client.get(self.start_url, params)
        self.assertIn('disabled for this warehouse', response.data['unavailable_reason'])

        response = self.client.get(self.start_url, params)
        self.assertEqual(response.data['unavailable_reason'], '')
        self.assertEqual([gateway['provider'] for gateway in response.data['gateways']], ['sslcommerz'])

        PaymentGateway.objects.get().scopes.clear()
        response = self.client.get(self.start_url, params)
        self.assertEqual(response.data['gateways'], [])
        self.assertIn('Assign SSLCommerz to POS', response.data['unavailable_reason'])

    def test_regular_local_pos_offers_configured_sandbox(self):
        params = {'warehouse': self.warehouse.pk, 'include_readiness': '1'}
        with self.settings(DEBUG=True, PAYMENT_SANDBOX_ENABLED=True, PAYMENT_CALLBACK_ORIGIN='http://127.0.0.1:8000',
                           ALLOWED_HOSTS=['testserver', '127.0.0.1']):
            response = self.client.get(self.start_url, params, HTTP_HOST='127.0.0.1:8000')
        self.assertEqual([gateway['mode'] for gateway in response.data['gateways']], ['sandbox'])
        self.assertEqual(response.data['unavailable_reason'], '')

    def test_pos_rejects_gateway_credentials_it_cannot_decrypt(self):
        params = {'warehouse': self.warehouse.pk, 'include_readiness': '1'}
        with self.settings(PAYMENT_GATEWAY_KEYS=(Fernet.generate_key().decode(),)):
            response = self.client.get(self.start_url, params)
            started = self.client.post(self.start_url, self.start_payload(), format='json')
        self.assertEqual(response.data['gateways'], [])
        self.assertIn('saved gateway credentials', response.data['unavailable_reason'])
        self.assertEqual(started.status_code, 400)
        self.assertFalse(PaymentAttempt.objects.exists())

    def test_loopback_origin_is_for_development_sandbox_only(self):
        params = {'warehouse': self.warehouse.pk}
        with self.settings(PAYMENT_CALLBACK_ORIGIN='http://127.0.0.1:8001', DEBUG=True):
            self.assertEqual(len(self.client.get(self.start_url, params).data), 1)
            with patch('common.services.sslcommerz.request_data', return_value={
                'status': 'SUCCESS', 'GatewayPageURL': 'https://sandbox.sslcommerz.com/pay',
            }) as request:
                response = self.client.post(self.start_url, self.start_payload(), format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(request.call_args.args[2]['success_url'].startswith('http://127.0.0.1:8001/'))
            self.assertNotIn('ipn_url', request.call_args.args[2])
        with self.settings(PAYMENT_CALLBACK_ORIGIN='http://127.0.0.1:8001', DEBUG=False):
            self.assertEqual(self.client.get(self.start_url, params).data, [])
        with self.settings(PAYMENT_CALLBACK_ORIGIN='http://127.0.0.1:8001', DEBUG=True,
                           PAYMENT_SANDBOX_ENABLED=False, PAYMENT_LIVE_WAREHOUSE=str(self.warehouse.pk)):
            self.assertEqual(self.client.get(self.start_url, params).data, [])
        with self.settings(PAYMENT_CALLBACK_ORIGIN='http://127.0.0.1.example.test:8001', DEBUG=True):
            self.assertEqual(self.client.get(self.start_url, params).data, [])

    def test_duplicate_session_and_notice_post_one_sale_and_refund(self):
        attempt = self.start()
        self.assertFalse(SalesOrder.objects.exists())
        self.assertEqual(self.client.post(reverse('sale:pos-draft'), {
            'key': str(self.key), 'revision': 1, 'cart': self.cart,
        }, format='json').status_code, 409)
        scope = reverse('common:payment-scope', args=['pos'])
        self.assertEqual(self.client.patch(scope, {'is_active': False, 'name': 'Till'}, format='json').status_code, 200)
        self.assertEqual(self.client.get(self.start_url, {'warehouse': self.warehouse.pk}).data, [])
        self.notice(attempt)
        self.notice(attempt)
        self.assertEqual(attempt.status, 'completed', attempt.review_reason)
        self.assertEqual(attempt.provider_net_amount, Decimal('19.50'))
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 0)
        payment = SalesPayment.objects.get()
        self.assertEqual(payment.account_id, self.clearing.pk)
        self.assertEqual(self.clearing.transactions.count(), 1)

        order = payment.sales_order
        sale_return = SalesReturn.objects.create(sales_order=order)
        SalesReturnItem.objects.create(sales_return=sale_return, sales_order_item=order.items.get(), quantity=1)
        with self.assertRaisesMessage(ValidationError, 'Verify the matching gateway refund'):
            complete_return(self.cashier, sale_return.pk)
        refund_url = reverse('common:payment-review-refund', args=[attempt.pk])
        reply = {'APIConnect': 'DONE', 'status': 'refunded', 'bank_tran_id': attempt.provider_reference,
                 'refund_ref_id': 'refund-1', 'tran_id': attempt.merchant_reference}
        with patch('common.services.sslcommerz.query_refund', return_value=reply):
            request = {'reference': 'refund-1', 'sales_return': sale_return.pk, 'statement_amount': '20.00'}
            response = self.client.post(refund_url, request, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(GatewayRefund.objects.get().confirmed_by, 'cashier')
        complete_return(self.cashier, sale_return.pk)
        self.assertEqual(self.clearing.transactions.count(), 2)

    def test_combo_online_checkout_posts_component_stock_once(self):
        ingredient = self.stock.product
        combo = Product.objects.create(name='Online bundle', sku='BUNDLE', currency_id='BDT', unit=ingredient.unit,
                                      product_type=ProductType.objects.get(uses_components=True),
                                      status_id='active', sale_price=20)
        ProductComponent.objects.create(combo=combo, product=ingredient, unit=ingredient.unit, quantity=1)
        self.cart['items'][0]['product'] = combo.pk
        attempt = self.start()
        self.notice(attempt)
        self.notice(attempt)
        self.assertEqual(attempt.status, 'completed', attempt.review_reason)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 0)
        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(SalesPayment.objects.count(), 1)
        self.assertEqual(attempt.ticket.receipt['items'][0]['components'][0]['sku'], ingredient.sku)

    def test_timeout_and_late_provider_success(self):
        with patch('common.services.sslcommerz.create_session', side_effect=ProviderUnavailable):
            result = self.client.post(self.start_url, self.start_payload(), format='json')
        self.assertEqual(result.status_code, 503)
        attempt = PaymentAttempt.objects.get()
        self.assertEqual(attempt.status, 'starting')
        self.assertEqual(POSTicket.objects.get().revision, 1)
        PaymentAttempt.objects.update(created_at=timezone.now() - timedelta(minutes=3))
        with patch('common.services.sslcommerz.verify', return_value={}):
            response = self.client.post(reverse('common:gateway-pos-attempt', args=[attempt.pk]), {}, format='json')
        self.assertEqual(response.data['status'], 'failed')
        self.notice(attempt)
        self.assertEqual(attempt.status, 'completed', attempt.review_reason)

    def test_verify_payment_returns_the_new_receipt_immediately(self):
        attempt = self.start()
        reply = {'status': 'VALID', 'risk_level': '0', 'amount': str(attempt.amount), 'currency': 'BDT',
                 'tran_id': attempt.merchant_reference, 'bank_tran_id': 'provider-verify', 'card_type': 'VISA'}
        with patch('common.services.sslcommerz.verify', return_value=reply):
            response = self.client.post(reverse('common:gateway-pos-attempt', args=[attempt.pk]), {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'completed', response.data)
        self.assertEqual(response.data['receipt']['tenders'][0]['reference'], 'provider-verify')
        self.assertEqual(response.data['receipt']['tenders'][0]['mode'], 'sandbox')

    def test_mismatches_risk_and_stock_change_require_review(self):
        attempt = self.start()
        self.notice(attempt, amount='19.99')
        self.assertEqual(attempt.status, 'review')
        self.assertFalse(SalesOrder.objects.exists())
        PaymentAttempt.objects.update(status='pending')
        self.notice(attempt, risk_level='1')
        self.assertEqual(attempt.status, 'review')
        self.assertIn('risk', attempt.review_reason)
        PaymentAttempt.objects.update(status='pending')
        Stock.objects.update(quantity=0)
        self.notice(attempt)
        self.assertEqual(attempt.status, 'review')
        self.assertFalse(SalesOrder.objects.exists())

    def test_callbacks_cannot_confirm_an_unverified_payment(self):
        attempt = self.start()
        with patch('common.services.sslcommerz.verify', return_value={}) as verifier:
            url = reverse('common:gateway-ipn', args=[attempt.pk])
            response = APIClient().post(url, {'tran_id': 'wrong', 'status': 'VALID', 'amount': '20.00'})
            self.assertEqual(response.status_code, 204)
            verifier.assert_not_called()
        self.assertFalse(SalesOrder.objects.exists())

    def test_payout_matches_existing_net_transfer_and_fee_once(self):
        attempt = self.start()
        self.notice(attempt)
        self.assertEqual(attempt.status, 'completed', attempt.review_reason)
        bank = FinancialAccount.objects.create(name='Settlement bank', type='bank', warehouse=self.warehouse)
        transfer, _ = post_transfer(self.cashier, source_account=self.clearing.pk, destination_account=bank.pk,
                                    amount=Decimal('19.50'), date=timezone.localdate(), reference='PAYOUT-1',
                                    request_key=uuid4())
        category = ExpenseCategory.objects.create(name='Gateway fees')
        expense = Expense.objects.create(warehouse=self.warehouse, category=category, payment_account=self.clearing,
                                         amount=Decimal('0.50'))
        complete_income_expense(self.cashier, Expense, expense.pk)
        fee = expense.payments.get().transactions.get()
        url = reverse('common:payment-review-payout')
        payload = {'attempts': [str(attempt.pk)], 'transfer': transfer.pk,
                   'reference': 'WRONG', 'fee_transaction': fee.pk}
        self.assertEqual(self.client.post(url, payload, format='json').status_code, 400)
        payload['reference'] = 'PAYOUT-1'
        response = self.client.post(url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.post(url, payload, format='json').data, response.data)
        attempt.refresh_from_db()
        self.assertEqual(attempt.payout.transfer_id, transfer.pk)
        self.assertEqual(self.clearing.transactions.count(), 3)
