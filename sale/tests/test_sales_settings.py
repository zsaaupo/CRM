from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.models import FinancialAccount
from inventory.models import Product, UnitOfMeasure
from people.models import Party
from sale.models import Discount, DiscountPlan, PosSettings, PosTable, RewardAward, RewardPolicy, RewardReversal, SalesOrder, SalesReturn, SalesReturnItem
from sale.services import complete_return
from warehouse.models import Stock, WareHouse


class SalesSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_superuser(username='sales-settings-admin')
        cls.customer = Party.objects.create(name='Customer', code='PROMO', is_customer=True)
        cls.warehouse = WareHouse.objects.create(name='Main', address='Main', phone='1')
        cls.unit = UnitOfMeasure.objects.create(code='PCS-PROMO', name='Piece')
        cls.product = Product.objects.create(
            sku='PROMO-SKU', name='Promotion product', unit=cls.unit, status_id='active',
            currency_id='BDT', sale_price=100, product_tax=10,
        )
        Stock.objects.create(warehouse=cls.warehouse, product=cls.product, quantity=20)
        cls.account = FinancialAccount.objects.create(name='Till', type='cash', warehouse=cls.warehouse)

    def setUp(self):
        self.client = APIClient()
        self.client.force_login(self.actor)
        self.today = timezone.localdate()

    def discount(self, **changes):
        plan = DiscountPlan.objects.get(name='Regular customers')
        values = {'starts_on': self.today, 'ends_on': self.today, 'weekdays': [self.today.weekday()],
                  'kind': Discount.Kind.PERCENT, 'value': 10, 'all_products': True, **changes}
        discount = Discount.objects.create(**values)
        discount.plans.add(plan)
        return discount

    def test_forms_validate_and_save_settings(self):
        result = self.client.post(reverse('common_pages:discount-plans-add'), {
            'name': 'Regular customers', 'customers': [self.customer.pk], 'is_active': 'on',
        })
        self.assertRedirects(result, reverse('common_pages:discount-plans'))
        plan = DiscountPlan.objects.get()
        fields = {'name': 'Ten percent', 'plans': [plan.pk], 'all_products': 'on', 'kind': 'percent',
                  'value': '110', 'starts_on': self.today, 'ends_on': self.today, 'weekdays': [self.today.weekday()],
                  'minimum_quantity': '0', 'is_active': 'on'}
        url = reverse('common_pages:discounts-add')
        self.assertContains(self.client.post(url, fields), 'Enter a percentage between 0 and 100.')
        self.assertRedirects(self.client.post(url, {**fields, 'value': '10'}), reverse('common_pages:discounts'))
        table_url = reverse('common_pages:pos-tables-add')
        fields = {'name': 'Table 1', 'warehouse': self.warehouse.pk, 'capacity': 0, 'is_active': 'on'}
        self.assertContains(self.client.post(table_url, fields), 'greater than or equal to 1')
        self.assertRedirects(self.client.post(table_url, {**fields, 'capacity': 4}), reverse('common_pages:pos-tables'))
        self.assertContains(self.client.get(reverse('common_pages:reward-points')), 'Reward points')

    def test_pos_uses_best_rule_validates_table_and_reverses_earned_points_once(self):
        plan = DiscountPlan.objects.create(name='Regular customers')
        plan.customers.add(self.customer)
        best = self.discount(name='Best', value=10)
        self.discount(name='Smaller', value=8, kind=Discount.Kind.FLAT)
        self.discount(name='Quantity not met', value=90, minimum_quantity=2)
        RewardPolicy.objects.create(is_active=True, amount_per_point=20, expiry_months=12)
        table = PosTable.objects.create(name='Table 1', capacity=4, warehouse=self.warehouse)
        cart = {'warehouse': self.warehouse.pk, 'customer': self.customer.pk, 'table': table.pk,
                'items': [{'product': self.product.pk, 'quantity': '1'}]}
        quote_url = reverse('sale:pos-quote')
        self.assertEqual(self.client.post(quote_url, cart, format='json').status_code, 400)
        PosSettings.objects.create(table_management=True)
        other = WareHouse.objects.create(name='Other', address='Other', phone='2')
        other_table = PosTable.objects.create(name='Other table', capacity=2, warehouse=other)
        self.assertEqual(self.client.post(quote_url, {**cart, 'table': other_table.pk}, format='json').status_code, 400)
        quote = self.client.post(quote_url, cart, format='json').data
        self.assertEqual((quote['promotion'], quote['tax'], quote['total']), ('10.00', '9.00', '99.00'))
        response = self.client.post(reverse('sale:pos-checkout'), {
            'key': str(uuid4()), 'cart': cart, 'quote': quote['quote'],
            'tenders': [{'method': 'cash', 'amount': '99', 'account': self.account.pk}],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['receipt']['table'], table.name)
        order = SalesOrder.objects.get()
        line = order.items.get()
        self.assertEqual((line.discount_rule, line.promotion_amount), (best, Decimal(10)))
        self.assertEqual(RewardAward.objects.get(sale=order).points, 4)
        best.is_active = False
        best.save()
        self.assertEqual(order.grand_total, Decimal(99))

        returned = SalesReturn.objects.create(sales_order=order)
        SalesReturnItem.objects.create(sales_return=returned, sales_order_item=line, quantity=1)
        self.assertTrue(complete_return(self.actor, returned.pk)[1])
        self.assertFalse(complete_return(self.actor, returned.pk)[1])
        self.assertEqual(RewardReversal.objects.get(sales_return=returned).points, 4)

    def test_regular_order_draft_reprices_when_customer_changes(self):
        plan = DiscountPlan.objects.create(name='Regular customers')
        plan.customers.add(self.customer)
        self.discount(name='Regular discount')
        created = self.client.post(reverse('sale:sales-order-list'), {
            'customer': self.customer.pk, 'warehouse': self.warehouse.pk, 'currency': 'BDT', 'exchange_rate': '1',
            'payment_account': self.account.pk,
            'items': [{'line_number': 1, 'product': self.product.pk, 'unit': self.unit.pk,
                       'quantity': '1', 'unit_price': '100', 'tax_rate': '10'}],
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        order = SalesOrder.objects.get()
        self.assertEqual(order.grand_total, Decimal(99))
        updated = self.client.patch(reverse('sale:sales-order-update', args=[order.pk]), {'customer': None}, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(order.grand_total, Decimal(110))
