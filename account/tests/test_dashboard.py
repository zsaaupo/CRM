from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounting.models import AccountTransaction, FinancialAccount, SalesPayment
from people.models import Party
from sale.models import SalesOrder
from warehouse.models import WareHouse
from warehouse.tests.helpers import assign_warehouse_role


class SalesDashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reader = get_user_model().objects.create_user('dashboard-reader')
        cls.today = timezone.localdate()
        cls.previous_year = cls.today.year - 1
        cls.branch = WareHouse.objects.create(name='Dashboard branch')
        cls.other_branch = WareHouse.objects.create(name='Restricted branch')
        cls.assignment = assign_warehouse_role(cls.reader, warehouse=cls.branch)
        cls.assignment.role.permissions.set(Permission.objects.filter(codename__in=[
            'view_salesorder', 'view_financialaccount', 'view_salespayment', 'view_accounttransaction',
        ]))
        customer = Party.objects.create(code='DASH-A', name='Visible customer', is_customer=True)
        outsider = Party.objects.create(code='DASH-B', name='Restricted customer', is_customer=True)
        order_date = date(cls.previous_year, 1, 2)
        options = {'order_date': order_date, 'exchange_rate': 1, 'currency_id': settings.INVENTORY_BASE_CURRENCY}
        order = SalesOrder.objects.create(customer=customer, warehouse=cls.branch, is_completed=True,
                                          shipping_cost=100, **options)
        SalesOrder.objects.create(customer=outsider, warehouse=cls.other_branch, is_completed=True,
                                  shipping_cost=900, **options)
        SalesOrder.objects.create(customer=customer, warehouse=cls.branch, shipping_cost=500, **options)
        account = FinancialAccount.objects.create(name='Dashboard cash', type='cash', warehouse=cls.branch)
        for value, posting_date in [(30, order_date), (50, cls.today)]:
            payment = SalesPayment.objects.create(sales_order=order, account=account, method='cash',
                                                   amount=value, date=posting_date)
            AccountTransaction.objects.create(account=account, sales_payment=payment, date=posting_date,
                                              direction='inflow', amount=value, balance_after=value)

    def setUp(self):
        self.client.force_login(self.reader)
        self.url = reverse('dashboard')

    def test_historical_cutoff_and_warehouse_scope_apply_to_all_views(self):
        response = self.client.get(self.url, {'year': self.previous_year})
        self.assertContains(response, 'Executive Overview')
        self.assertContains(response, 'data-dashboard-chart="timeline"')
        quarterly = response.context['charts'][0]['data']
        self.assertEqual(quarterly[0][1:], (Decimal('100'), Decimal('30'), 1))
        self.assertNotContains(response, 'Restricted branch')
        self.assertNotContains(response, 'Welcome back')

        response = self.client.get(self.url, {'view': 'risk', 'year': self.previous_year})
        self.assertContains(response, 'data-dashboard-chart="scatter"')
        self.assertEqual(response.context['charts'][1]['data'], [('Visible customer', Decimal('70'))])

        response = self.client.get(self.url, {'view': 'customers', 'sort': 'invoiced'})
        self.assertContains(response, 'Visible customer')
        self.assertNotContains(response, 'Restricted customer')
        totals = response.context['league_totals']
        self.assertEqual((totals.invoiced, totals.collected, totals.outstanding),
                         (Decimal('100'), Decimal('80'), Decimal('20')))
        self.assertContains(response, 'aria-sort="descending">Invoiced')

    def test_unavailable_warehouse_filter_returns_no_sales_data(self):
        response = self.client.get(self.url, {'warehouse': self.other_branch.pk})
        self.assertContains(response, 'Choose a year and warehouse available')
        self.assertNotContains(response, 'data-dashboard-chart')

    def test_payment_data_requires_ledger_permissions(self):
        perm = Permission.objects.get(content_type__app_label='accounting', codename='view_accounttransaction')
        self.assignment.role.permissions.remove(perm)
        response = self.client.get(self.url, {'view': 'customers'})
        self.assertContains(response, 'Visible customer')
        self.assertContains(response, 'Collection figures require access')
        self.assertNotContains(response, '>Outstanding</th>')
        self.assertNotContains(response, '80.00')

        response = self.client.get(self.url, {'view': 'risk'})
        self.assertNotContains(response, 'data-dashboard-chart="scatter"')
        self.assertContains(response, 'data-dashboard-chart="treemap"')
