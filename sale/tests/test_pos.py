from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from time import sleep
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.models import FinancialAccount, SalesPayment
from accounting.services import sales_payment_totals
from audit_log.models import AuditLog
from common.models import ProductStatus, TradeStatus
from inventory.models import Currency, Product, ProductType, UnitOfMeasure
from people.models import Party
from sale.models import Coupon, GiftCard, POSTicket, PosSettings, SalesOrder, SalesReturn, SalesReturnItem
from sale.permissions import POS_PERMS
from sale.services import complete_return, issue_card
from warehouse.models import RoleWarehouseAccess, Stock, WareHouse


class POSCheckoutTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser(username='cashier')
        self.client = APIClient()
        self.client.force_login(self.actor)
        self.w = WareHouse.objects.create(name='Main', address='Main', phone='1')
        self.unit = UnitOfMeasure.objects.create(code='PC', name='Piece')
        self.product = Product.objects.create(name='Scanner', sku='POS1', barcode='00101', currency_id='BDT',
                                              unit=self.unit, status_id='active', sale_price=10, product_tax=10,
                                              is_featured=True)
        self.stock = Stock.objects.create(warehouse=self.w, product=self.product, quantity=2)
        self.account = FinancialAccount.objects.create(type='cash', warehouse=self.w, name='Till')
        self.cart = dict(warehouse=self.w.pk, items=[dict(product=self.product.pk, quantity='2')])
        self.key = str(uuid4())

    def post(self, name, data):
        return self.client.post(reverse('sale:pos-' + name), data, format='json')

    def payload(self, tenders, revision=0):
        result = self.post('quote', self.cart)
        self.assertEqual(result.status_code, 200, result.data)
        return dict(key=self.key, cart=self.cart, revision=revision, quote=result.data['quote'], tenders=tenders)

    def test_catalog_and_page(self):
        self.assertContains(self.client.get(reverse('sale_pages:pos')), 'Take payment')
        for params in ({'scan': '00101'}, {'scan': 'pos1'}, {'featured': '1'}):
            response = self.client.get(reverse('sale:pos-catalog'), {'warehouse': self.w.pk, **params})
            self.assertEqual([p['id'] for p in response.data['results']], [self.product.pk])

    def test_admin_can_save_pos_defaults_with_an_active_warehouse(self):
        url = reverse('common_pages:pos-settings')
        branch = WareHouse.objects.create(name='Branch', address='Branch', phone='2', is_active=False)
        self.assertContains(self.client.get(url), 'aria-controls="settings-submenu" aria-expanded="true"')
        invalid = self.client.post(url, {'default_warehouse': branch.pk, 'featured_only': 'on'})
        self.assertTrue(invalid.context['form'].has_error('default_warehouse'))
        self.assertFalse(PosSettings.objects.exists())

        branch.is_active = True
        branch.save(update_fields=['is_active'])
        saved = self.client.post(url, {'default_warehouse': branch.pk, 'featured_only': 'on'})
        self.assertRedirects(saved, url)
        defaults = PosSettings.objects.get()
        self.assertEqual(defaults.default_warehouse_id, branch.pk)
        self.assertTrue(defaults.featured_only)
        self.assertTrue(AuditLog.objects.filter(resource='sale.possettings', actor=self.actor.username).exists())

        pos = self.client.get(reverse('sale_pages:pos'))
        self.assertContains(pos, f'<option value="{branch.pk}" selected>Branch</option>')
        self.assertContains(pos, 'id="featured" checked')

        branch.is_active = False
        branch.save(update_fields=['is_active'])
        pos = self.client.get(reverse('sale_pages:pos'))
        self.assertContains(pos, f'<option value="{self.w.pk}">Main</option>')
        self.assertNotContains(pos, f'<option value="{branch.pk}"')

    def test_pos_settings_respect_role_permissions_and_warehouse_scope(self):
        settings_url = reverse('common_pages:pos-settings')
        pos_url = reverse('sale_pages:pos')
        branch = WareHouse.objects.create(name='Other branch', address='Branch', phone='2')
        PosSettings.objects.create(default_warehouse=branch)
        operator = get_user_model().objects.create_user(username='branch-cashier')
        role = Group.objects.create(name='Branch POS operator')
        codename_list = [name.split('.')[1] for name in (*POS_PERMS, 'sale.view_possettings', 'sale.change_possettings')]
        role.permissions.add(*Permission.objects.filter(content_type__app_label='sale', codename__in=codename_list))
        operator.groups.add(role)
        scope = RoleWarehouseAccess.objects.create(role=role, warehouse=self.w)
        self.client.force_login(operator)

        self.assertEqual(self.client.get(settings_url).status_code, 403)
        self.assertEqual(self.client.post(settings_url, {'default_warehouse': self.w.pk}).status_code, 403)
        pos = self.client.get(pos_url)
        self.assertContains(pos, f'<option value="{self.w.pk}">Main</option>')
        self.assertNotContains(pos, 'Other branch')
        self.assertNotContains(pos, f'href="{settings_url}"')

        scope.all_warehouses = True
        scope.warehouse = None
        scope.save()
        role.permissions.remove(Permission.objects.get(content_type__app_label='sale', codename='change_possettings'))
        self.assertNotContains(self.client.get(settings_url), 'Save POS settings')
        self.assertEqual(self.client.post(settings_url, {'default_warehouse': self.w.pk}).status_code, 403)
        self.assertEqual(PosSettings.objects.get().default_warehouse_id, branch.pk)

    def test_fractional_sale_promotion_discounts_card_and_cheque(self):
        today = timezone.localdate()
        promotion_date = today - timedelta(days=1)
        Product.objects.filter(pk=self.product.pk).update(
            promo_price=8, promo_start_date=promotion_date, promo_end_date=promotion_date,
        )
        catalog_url = reverse('sale:pos-catalog')
        active = self.client.get(catalog_url, {'warehouse': self.w.pk, 'date': promotion_date}).data['results'][0]
        self.assertEqual((Decimal(active['price']), Decimal(active['regular_unit_price'])), (8, 10))
        expired = self.client.get(catalog_url, {'warehouse': self.w.pk, 'date': today}).data['results'][0]
        self.assertEqual(Decimal(expired['price']), 10)
        self.assertNotIn('regular_unit_price', expired)
        expired_quote = self.post('quote', {**self.cart, 'date': today.isoformat()})
        self.assertNotIn('regular_unit_price', expired_quote.data['items'][0])

        bank = FinancialAccount.objects.create(name='Bank', type='bank', warehouse=self.w)
        self.cart.update(date=promotion_date.isoformat(),
                         items=[dict(product=self.product.pk, quantity='1.5', unit_discount='1')],
                         discount_type='percentage', discount=10, tax_rate=5, shipping='0.50')
        quote_line = self.post('quote', self.cart).data['items'][0]
        self.assertEqual((Decimal(quote_line['unit_price']), Decimal(quote_line['regular_unit_price'])), (8, 10))
        payload = self.payload([dict(method='card', amount='5.00', reference='terminal-01', account=bank.pk),
                                dict(method='cheque', amount='5.42', reference='cheque-01', account=bank.pk)])
        response = self.post('checkout', payload)
        self.assertEqual(response.status_code, 200, response.data)
        receipt = response.data['receipt']
        self.assertEqual((receipt['subtotal'], receipt['discount'], receipt['tax'], receipt['total']),
                         ('10.50', '1.05', '0.47', '10.42'))
        self.assertEqual((Decimal(receipt['items'][0]['unit_price']),
                          Decimal(receipt['items'][0]['regular_unit_price'])), (8, 10))
        self.assertEqual([p['method'] for p in receipt['tenders']], ['card', 'cheque'])
        self.assertEqual(bank.transactions.first().balance_after, Decimal('10.42'))
        self.assertEqual(self.client.get(reverse('sale:pos-history'), {'warehouse': self.w.pk}).data['results'][0]['key'], self.key)
        Product.objects.filter(pk=self.product.pk).update(promo_price=None, sale_price=12)
        reprint = self.client.get(reverse('sale:pos-ticket', args=[self.key]))
        self.assertEqual(reprint.data['receipt'], receipt)

    def test_park_resume_split_coupon_cash_change_return(self):
        coupon = Coupon.objects.create(code='POS', kind='flat', value=2, quantity=1, created_by=self.actor)
        card = issue_card(dict(amount=Decimal('9'), expired_date=timezone.localdate()), self.actor)
        self.cart.update(coupon='pos', shipping='1')
        draft = self.post('draft', dict(key=self.key, revision=0, cart=self.cart))
        self.assertEqual(draft.status_code, 200, draft.data)
        self.assertFalse(SalesOrder.objects.exists())
        payload = self.payload([dict(method='gift_card', card_no=card.card_no, amount='9'),
                                dict(method='cash', account=self.account.pk, amount='11.80', received='20')], 1)
        result = self.post('checkout', payload)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['receipt']['tenders'][1]['change'], '8.20')
        self.assertEqual(self.post('checkout', payload).data['order'], result.data['order'])
        coupon.refresh_from_db(); card.refresh_from_db(); self.stock.refresh_from_db()
        self.assertEqual((coupon.used, card.balance, self.stock.quantity), (1, 0, 0))
        order = SalesOrder.objects.get()
        self.assertEqual(sales_payment_totals(order), (Decimal('20.80'), Decimal('20.80'), 0))
        self.assertEqual(SalesPayment.objects.get().amount, Decimal('11.80'))
        returned = SalesReturn.objects.create(sales_order=order)
        SalesReturnItem.objects.create(sales_return=returned, sales_order_item=order.items.get(), quantity=1)
        complete_return(self.actor, returned.pk)
        card.refresh_from_db()
        self.assertEqual(card.balance, 9)
        self.assertEqual(returned.refund_payments.get().amount, Decimal('.90'))
        self.assertEqual(sales_payment_totals(order)[2], Decimal('9.90'))

    def test_combo_shares_component_stock_and_returns_the_original_recipe(self):
        self.stock.quantity = 5
        self.stock.save(update_fields=['quantity'])
        juice = Product.objects.create(name='Juice', sku='JUICE', currency_id='BDT', unit=self.unit, status_id='active')
        juice_stock = Stock.objects.create(warehouse=self.w, product=juice, quantity=2)
        combo_type = ProductType.objects.get(uses_components=True)
        recipe = [{'product': self.product.pk, 'quantity': '2'}, {'product': juice.pk, 'quantity': '1'}]
        new_combo = dict(name='Lunch Deal', sku='LUNCH', product_type=combo_type.code, unit=self.unit.pk,
                         currency='BDT', sale_price='20', status='active')
        invalid = self.client.post(reverse('inventory:product-list'), {**new_combo, 'combo_components': [recipe[0]] * 2},
                                   format='json')
        self.assertEqual(invalid.status_code, 400, invalid.data)
        self.assertFalse(Product.objects.filter(sku='LUNCH').exists())
        created = self.client.post(reverse('inventory:product-list'), {**new_combo, 'combo_components': recipe}, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        combo_id = created.data['product']['id']
        update_url = reverse('inventory:product-update', args=[combo_id])
        catalog = self.client.get(reverse('sale:pos-catalog'), {'warehouse': self.w.pk, 'scan': 'LUNCH'})
        self.assertEqual(catalog.data['results'][0]['available_combos'], 2)

        self.cart['items'] = [dict(product=combo_id, quantity='0.5')]
        self.assertEqual(self.post('quote', self.cart).status_code, 400)
        self.cart['items'] = [dict(product=combo_id, quantity='2'), dict(product=self.product.pk, quantity='2')]
        short = self.post('quote', self.cart)
        self.assertEqual(short.status_code, 400, short.data)
        self.assertIn(self.product.sku, str(short.data))

        self.cart['items'][1]['quantity'] = '1'
        payload = self.payload([dict(method='cash', amount='51.00', account=self.account.pk)])
        edited = [dict(recipe[0], quantity='1'), recipe[1]]
        self.assertEqual(self.client.patch(update_url, {'combo_components': edited}, format='json').status_code, 200)
        self.assertEqual(self.post('checkout', payload).status_code, 409)
        self.assertFalse(SalesOrder.objects.exists())

        self.assertEqual(self.client.patch(update_url, {'combo_components': recipe}, format='json').status_code, 200)
        completed = self.post('checkout', payload)
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertEqual(self.post('checkout', payload).data['order'], completed.data['order'])
        self.assertEqual(completed.data['receipt']['items'][0]['components'][0]['quantity'], '2.000000')
        self.stock.refresh_from_db()
        juice_stock.refresh_from_db()
        self.assertEqual((self.stock.quantity, juice_stock.quantity), (0, 0))
        self.assertFalse(Stock.objects.filter(product_id=combo_id).exists())

        self.assertEqual(self.client.patch(update_url, {'combo_components': edited}, format='json').status_code, 200)
        order = SalesOrder.objects.get()
        returned = SalesReturn.objects.create(sales_order=order)
        SalesReturnItem.objects.create(sales_return=returned, sales_order_item=order.items.get(product_id=combo_id), quantity=1)
        complete_return(self.actor, returned.pk)
        self.stock.refresh_from_db()
        juice_stock.refresh_from_db()
        self.assertEqual((self.stock.quantity, juice_stock.quantity), (2, 1))
        receipt = self.client.get(reverse('sale:pos-ticket', args=[self.key])).data['receipt']
        self.assertEqual(receipt, completed.data['receipt'])

    def test_stock_failure_and_invalid_second_tender_roll_back(self):
        card = issue_card(dict(amount=Decimal('4'), expired_date=timezone.localdate()), self.actor)
        payload = self.payload([dict(method='gift_card', card_no=card.card_no, amount='4'),
                                dict(method='card', account=self.account.pk, reference='test-ref', amount='18')])
        self.assertEqual(self.post('checkout', payload).status_code, 400)
        self.stock.refresh_from_db(); card.refresh_from_db()
        self.assertEqual((self.stock.quantity, card.balance), (2, 4))
        self.assertFalse(POSTicket.objects.exists())
        Stock.objects.update(quantity=0)
        payload['tenders'] = [dict(method='cash', account=self.account.pk, amount='22')]
        self.assertEqual(self.post('checkout', payload).status_code, 400)
        self.assertFalse(SalesOrder.objects.exists())

    def test_deposit_ownership_and_stale_price(self):
        owner = Party.objects.create(name='Customer', code='DP', is_customer=True)
        self.cart['customer'] = owner.pk
        response = self.client.post(reverse('sale:gift-cards'), dict(customer_id=owner.pk, amount='22',
                                    is_deposit=True), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        tender = [dict(method='deposit', amount='22')]
        payload = self.payload(tender)
        Product.objects.update(sale_price=11)
        self.assertEqual(self.post('checkout', payload).status_code, 409)
        Product.objects.update(sale_price=10)
        self.cart['customer'] = None
        self.assertEqual(self.post('checkout', self.payload(tender)).status_code, 400)
        self.cart['customer'] = owner.pk
        self.assertEqual(self.post('checkout', self.payload(tender)).status_code, 200)
        self.assertEqual(GiftCard.objects.get().balance, 0)
        self.assertFalse(SalesPayment.objects.exists())

    def test_cancel_draft_conflict_and_scope(self):
        draft = dict(key=self.key, revision=0, cart=self.cart)
        self.assertEqual(self.post('draft', draft).status_code, 200)
        url = reverse('sale:pos-ticket', args=[self.key])
        self.assertEqual(self.client.post(url, {'revision': 1}, format='json').status_code, 200)
        self.assertEqual(self.post('checkout', self.payload([], 1)).status_code, 409)
        self.client.force_login(get_user_model().objects.create_user(username='unassigned'))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.post('quote', self.cart).status_code, 403)


class POSRetryTests(TransactionTestCase):
    def test_concurrent_identical_checkout_posts_once(self):
        actor = get_user_model().objects.create_superuser(username='retry-cashier')
        warehouse = WareHouse.objects.create(name='Till', address='Main', phone='1')
        account = FinancialAccount.objects.create(type='cash', name='Till cash', warehouse=warehouse)
        Currency.objects.get_or_create(code='BDT', defaults={'name': 'Taka', 'exchange_rate': 1})
        TradeStatus.objects.get_or_create(code='draft', defaults={'name': 'Draft'})
        ProductType.objects.get_or_create(code='goods', defaults={'name': 'Goods'})
        ProductStatus.objects.get_or_create(code='active', defaults={'name': 'Active'})
        unit = UnitOfMeasure.objects.create(name='Pieces', code='PCS')
        product = Product.objects.create(name='Item', sku='LAST', unit=unit, currency_id='BDT', status_id='active', sale_price=5)
        stock = Stock.objects.create(product=product, warehouse=warehouse, quantity=1)
        cart = dict(warehouse=warehouse.pk, items=[dict(product=product.pk, quantity=1)])
        client = APIClient()
        client.force_authenticate(actor)
        quote = client.post(reverse('sale:pos-quote'), cart, format='json').data['quote']
        payload = dict(key=str(uuid4()), cart=cart, quote=quote, tenders=[dict(method='cash', account=account.pk, amount=5)])
        start = Barrier(2)

        def submit(_):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(get_user_model().objects.get(pk=actor.pk))
                start.wait(timeout=10)
                for _ in range(30):
                    response = client.post(reverse('sale:pos-checkout'), payload, format='json')
                    if response.status_code != 409:
                        self.assertEqual(response.status_code, 200, response.data)
                        return response.data['order']
                    sleep(.03)
                self.fail('The concurrent checkout never resolved.')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            orders = list(pool.map(submit, range(2)))
        stock.refresh_from_db()
        self.assertEqual(orders, [SalesOrder.objects.get().pk] * 2)
        self.assertEqual((stock.quantity, SalesPayment.objects.get().amount, POSTicket.objects.count()), (0, 5, 1))
