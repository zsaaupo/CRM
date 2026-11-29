from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounting.models import AccountTransaction, FinancialAccount, SalesPayment
from inventory.models import Product, UnitOfMeasure
from people.models import Party
from purchase.models import PurchaseOrder, PurchaseOrderItem
from report.analytics_catalog import ANALYTICS_REPORTS
from report.models import CustomerGroup, CustomerGroupMembership, DailySalesObjective, ProductExpiryLot, StockThreshold
from sale.models import Chalan, POSTicket, SalesOrder, SalesOrderItem, SalesReturn, SalesReturnItem
from warehouse.models import Stock, WareHouse
from warehouse.tests.helpers import assign_warehouse_role


class AnalyticsReportsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.admin = get_user_model().objects.create_superuser('analytics-superuser')
        cls.reader = get_user_model().objects.create_user('analytics-reader')
        cls.main = WareHouse.objects.create(name='Main analytics warehouse')
        cls.other = WareHouse.objects.create(name='Other analytics warehouse')
        cls.assignment = assign_warehouse_role(cls.reader, warehouse=cls.main)
        cls.assignment.role.permissions.set(Permission.objects.filter(codename__in=[
            'view_salesorder', 'view_financialaccount', 'view_accounttransaction', 'view_salespayment',
        ]))
        cls.unit = UnitOfMeasure.objects.create(name='Analytics pieces', code='AN-PCS')
        cls.product = Product.objects.create(name='Analytics product', sku='AN-001', unit=cls.unit,
                                             currency_id=settings.INVENTORY_BASE_CURRENCY)
        cls.party = Party.objects.create(code='AN-PARTY', name='Analytics contact', is_customer=True, is_supplier=True)
        Party.objects.create(code='AN-BILLER', name='Analytics biller', is_biller=True)
        group = CustomerGroup.objects.create(name='Wholesale')
        CustomerGroupMembership.objects.create(customer=cls.party, group=group)
        cls.stock = Stock.objects.create(warehouse=cls.main, product=cls.product, quantity=2)
        StockThreshold.objects.create(stock=cls.stock, quantity=5)
        ProductExpiryLot.objects.create(stock=cls.stock, quantity=2, lot_number='AN-LOT-1',
                                        expiry_date=cls.today + timedelta(days=10))
        DailySalesObjective.objects.create(warehouse=cls.main, date=cls.today, amount=60)

        options = {'order_date': cls.today, 'exchange_rate': 1, 'currency_id': settings.INVENTORY_BASE_CURRENCY}
        cls.sale = SalesOrder.objects.create(customer=cls.party, warehouse=cls.main, is_completed=True,
                                             shipping_cost=2, order_number='AN-SALE', **options)
        branch_sale = SalesOrder.objects.create(customer=cls.party, warehouse=cls.other, is_completed=True,
                                                shipping_cost=999, order_number='AN-OTHER', **options)
        SalesOrder.objects.create(customer=cls.party, warehouse=cls.main, shipping_cost=1000, **options)
        item = SalesOrderItem.objects.create(sales_order=cls.sale, product=cls.product, unit=cls.unit,
                                              line_number=1, quantity=4, unit_price=10)
        returned = SalesReturn.objects.create(sales_order=cls.sale, is_completed=True, completed_at=timezone.now())
        SalesReturnItem.objects.create(sales_return=returned, sales_order_item=item, quantity=1)
        POSTicket.objects.create(key=uuid4(), cashier=cls.reader, warehouse=cls.main, order=cls.sale)
        purchase = PurchaseOrder.objects.create(supplier=cls.party, warehouse=cls.main, is_received=True, **options)
        PurchaseOrderItem.objects.create(purchase_order=purchase, product=cls.product, unit=cls.unit,
                                          line_number=1, quantity=2, unit_price=8)
        Chalan.objects.create(customer=cls.party, warehouse=cls.main, shipping_address='Example address')

        account = FinancialAccount.objects.create(name='Analytics cash', type='cash', warehouse=cls.main)
        for order, value, reference in [(cls.sale, 12, 'Visible payment'), (branch_sale, 11, 'Outside branch')]:
            payment = SalesPayment.objects.create(sales_order=order, account=account, method='cash',
                                                   amount=value, reference=reference)
            AccountTransaction.objects.create(account=account, sales_payment=payment, date=cls.today,
                                                amount=value, direction='inflow', balance_after=value)

    def api(self, key, **filters):
        return self.client.get(reverse(f'report:analytics-{key}'), filters)

    def test_all_22_reports_have_distinct_pages_and_return_scoped_report_data(self):
        self.client.force_login(self.admin)
        index = self.client.get(reverse('report_pages:index'))
        self.assertEqual(len(ANALYTICS_REPORTS), 22)
        for key, spec in ANALYTICS_REPORTS.items():
            with self.subTest(key=key):
                url = reverse(f'report_pages:{key}')
                self.assertContains(index, f'href="{url}"')
                self.assertContains(self.client.get(url), spec.title)
                response = self.api(key)
                self.assertEqual(response.status_code, 200, response.content)
                payload = response.json()
                self.assertEqual(payload['title'], spec.title)
                self.assertTrue(payload['columns'])
                self.assertTrue(payload['rows'])

    def test_summary_and_trends_use_posted_documents_and_respect_warehouse_scope(self):
        self.client.force_login(self.reader)
        summary = {row['cells'][0]: row for row in self.api('summary').json()['rows']}
        self.assertEqual(Decimal(summary['Completed sales']['cells'][2]), Decimal('42'))
        self.assertEqual(Decimal(summary['Posted payment inflow']['cells'][2]), Decimal('12'))
        self.assertEqual(Decimal(summary['Customer balances due']['cells'][2]), Decimal('30'))
        self.assertNotIn('Received purchases', summary)
        self.assertIn('as_of=', summary['Customer balances due']['url'])
        self.assertEqual(self.api('purchase').status_code, 403)
        self.assertEqual(self.api('sale', warehouse=self.other.pk).status_code, 400)
        rows = self.api('sale').json()['rows']
        self.assertEqual([row['cells'][0] for row in rows], ['AN-SALE'])
        for key in ('daily-sale', 'monthly-sale', 'sale-chart'):
            totals = dict(self.api(key).json()['totals'])
            self.assertEqual(totals['Orders'], 1)
            self.assertEqual(Decimal(totals[f'Total ({settings.INVENTORY_BASE_CURRENCY})']), Decimal('42'))
        self.assertEqual([row['cells'][3] for row in self.api('payment').json()['rows']], ['Visible payment'])

    def test_returns_configurable_reports_and_invalid_filters(self):
        self.client.force_login(self.admin)
        best_seller = self.api('best-seller').json()['rows'][0]['cells']
        self.assertEqual((Decimal(best_seller[3]), Decimal(best_seller[4])), (Decimal('3'), Decimal('30')))
        self.assertEqual(self.api('best-seller', metric='quantity').status_code, 400)
        self.assertEqual(self.api('daily-sale', start_date='2050-01-01', end_date='2049-01-01').status_code, 400)
        self.assertEqual(self.api('customer-group').json()['rows'][0]['cells'][0], 'Wholesale')
        self.assertEqual(self.api('product-expiry').json()['rows'][0]['cells'][3], 'AN-LOT-1')
        self.assertEqual(self.api('product-quantity-alert').json()['count'], 1)
        self.assertEqual(self.api('product-quantity-alert', threshold='1').json()['count'], 0)
        self.assertEqual(Decimal(self.api('daily-sale-objective').json()['rows'][0]['cells'][4]), Decimal('70'))
        self.assertEqual(self.api('user').json()['rows'][0]['cells'][0], self.reader.username)
        self.assertEqual(self.api('biller').json()['rows'][0]['cells'][0], 'AN-BILLER')
