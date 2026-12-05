from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounting.models import AccountTransaction, FinancialAccount, PurchasePayment, SalesPayment
from inventory.models import Product, UnitOfMeasure
from people.models import Party
from purchase.models import PurchaseOrder, PurchaseOrderItem
from sale.models import SalesReturn, SalesReturnItem
from sale.services import complete_return
from warehouse.models import Stock, WareHouse
from warehouse.tests.helpers import assign_warehouse_role

from .models import TaxClassification, TaxDirection, TaxDocument, TaxPeriod, TaxRegistration, TaxRule, TaxWarehouse


class VATWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_superuser(username='tax-operator')
        cls.today = timezone.localdate()
        cls.warehouse = WareHouse.objects.create(name='VAT warehouse', address='Dhaka', phone='1')
        cls.unit = UnitOfMeasure.objects.create(code='TAX-PC', name='Pieces')
        cls.product = Product.objects.create(name='VAT product', sku='VAT-1', unit=cls.unit, currency_id='BDT',
                                             sale_price=115, product_tax=7, status_id='active')
        cls.account = FinancialAccount.objects.create(name='VAT bank', type='bank', opening_balance=1000,
                                                      warehouse=cls.warehouse)
        cls.vendor = Party.objects.create(name='VAT supplier', code='TAX-SUP', bin_number='TEST-BIN', is_supplier=True)
        cls.registration = TaxRegistration.objects.create(name='VAT company', bin_number='COMPANY-BIN', address='Dhaka',
                                                           enabled_from=cls.today, is_enabled=True)
        TaxWarehouse.objects.create(warehouse=cls.warehouse, registration=cls.registration)
        cls.period = TaxPeriod.objects.create(registration=cls.registration, starts_on=cls.today, ends_on=cls.today,
                                              due_on=cls.today + timedelta(days=15), return_form=TaxPeriod.ReturnForm.TRADER)
        for direction in TaxDirection:
            TaxRule.objects.create(registration=cls.registration, product=cls.product, direction=direction,
                                   classification=TaxClassification.STANDARD, rate=15, legal_reference='Test rule',
                                   effective_from=cls.today, inclusive=direction == TaxDirection.SALE)

    def setUp(self):
        self.client = APIClient()
        self.client.force_login(self.actor)

    def create_purchase(self):
        order = PurchaseOrder.objects.create(currency_id='BDT', exchange_rate=1, warehouse=self.warehouse,
                                             supplier=self.vendor, payment_account=self.account)
        PurchaseOrderItem.objects.create(purchase_order=order, line_number=1, product=self.product, unit=self.unit,
                                         quantity=2, unit_price=100)
        return order

    def save_supplier_invoice(self, order, *, number='SUP-001', vat='30', total='230', vds='10', tds='5'):
        return self.client.put(reverse('tax_management:supplier-invoice', args=[order.pk]), {
            'number': number, 'invoice_date': self.today.isoformat(), 'tax_amount': vat, 'total': total,
            'evidence_reference': 'Supplier copy', 'vds': vds, 'tds': tds, 'withholding_reference': 'Approved basis',
        }, format='json')

    def receive(self, order):
        return self.client.post(reverse('purchase:purchase-order-receive'),
                                {'purchase_id': order.pk, 'is_received': True}, format='json')

    def checkout(self, quantity=2):
        Stock.objects.get_or_create(warehouse=self.warehouse, product=self.product, defaults={'quantity': quantity})
        cart = {'warehouse': self.warehouse.pk, 'items': [{'product': self.product.pk, 'quantity': str(quantity)}]}
        quote = self.client.post(reverse('sale:pos-quote'), cart, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        checkout = self.client.post(reverse('sale:pos-checkout'), {
            'key': str(uuid4()), 'revision': 0, 'cart': cart, 'quote': quote.data['quote'],
            'tenders': [{'method': 'card', 'account': self.account.pk, 'amount': quote.data['total'], 'reference': 'POS-1'}],
        }, format='json')
        self.assertEqual(checkout.status_code, 200, checkout.data)
        return quote.data, checkout.data['receipt']

    def test_inclusive_pos_uses_same_total_for_quote_receipt_payment_and_return(self):
        quote, receipt = self.checkout()
        original = TaxDocument.objects.get(kind=TaxDocument.Kind.SALE)
        self.assertEqual((quote['tax'], quote['total'], receipt['vat_invoice']), ('30.00', '230.00', original.number))
        self.assertEqual(SalesPayment.objects.get().amount, Decimal('230'))
        self.assertEqual((original.net_amount, original.base_tax, original.total), (200, 30, 230))
        self.assertContains(self.client.get(reverse('tax_pages:document', args=[original.pk])), original.number)
        self.assertContains(self.client.get(reverse('tax_pages:resource', args=['rules'])), 'VAT product')

        TaxRule.objects.filter(direction=TaxDirection.SALE).update(rate=5)
        line = original.sale.items.get()
        for _ in range(2):
            record = SalesReturn.objects.create(sales_order=original.sale, return_date=self.today)
            SalesReturnItem.objects.create(sales_return=record, sales_order_item=line, quantity=1)
            complete_return(self.actor, record.pk)
            complete_return(self.actor, record.pk)
        self.assertEqual(list(original.adjustments.values_list('base_tax', flat=True)), [Decimal('15'), Decimal('15')])
        self.assertEqual(SalesPayment.objects.filter(sales_return__isnull=False).count(), 2)
        original.refresh_from_db()
        self.assertEqual(original.snapshot['rows'][0]['rate'], '15.0000')

    def test_supplier_settlement_and_credit_review_reconcile_to_period(self):
        order = self.create_purchase()
        saved = self.save_supplier_invoice(order)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.receive(order).status_code, 200)
        self.assertFalse(self.receive(order).data['received_now'])
        document = TaxDocument.objects.get(purchase=order)
        self.assertEqual(document.base_tax, Decimal('30'))
        self.assertEqual(PurchasePayment.objects.get().amount, Decimal('215'))
        url = reverse('tax_management:credit', args=[document.pk])
        payload = {'period': self.period.pk, 'eligible': '20', 'claimed': '18', 'evidence_reference': 'Verified invoice'}
        self.assertEqual(self.client.post(url, payload, format='json').status_code, 201)
        self.assertEqual(self.client.post(url, payload, format='json').status_code, 400)
        data = self.client.get(reverse('tax_management:period', args=[self.period.pk])).data
        self.assertEqual(Decimal(data['totals']['Claimed input VAT']), 18)
        self.assertEqual(Decimal(data['settlements']['VDS withheld']), 10)
        self.assertEqual(Decimal(data['settlements']['TDS withheld']), 5)
        export = self.client.get(reverse('tax_pages:period-export', args=[self.period.pk]))
        self.assertContains(export, 'SUP-001')
        self.assertEqual(self.client.get(reverse('tax_pages:period', args=[self.period.pk])).status_code, 200)

    def test_failed_supplier_match_rolls_back_stock_payment_and_tax_document(self):
        order = self.create_purchase()
        self.assertEqual(self.save_supplier_invoice(order, vat='29').status_code, 200)
        response = self.receive(order)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('supplier_invoice', response.data['errors'])
        order.refresh_from_db()
        self.assertFalse(order.is_received)
        self.assertFalse(Stock.objects.exists())
        self.assertFalse(TaxDocument.objects.exists())
        self.assertFalse(PurchasePayment.objects.exists())

    def test_supplier_invoice_after_receipt_uses_frozen_values_without_another_payment(self):
        order = self.create_purchase()
        received = self.receive(order)
        self.assertEqual(received.status_code, 200, received.data)
        self.assertFalse(TaxDocument.objects.exists())
        self.assertEqual(PurchasePayment.objects.get().amount, 230)
        invoice_page = reverse('tax_pages:supplier-invoice', args=[order.pk])
        self.assertContains(self.client.get(invoice_page), 'Save invoice')
        TaxRule.objects.filter(direction=TaxDirection.PURCHASE).update(rate=5)
        response = self.client.post(invoice_page, {'number': 'SUP-LATE', 'invoice_date': str(self.today),
                                                   'tax_amount': '30', 'total': '230', 'evidence_reference': 'Supplier copy'})
        self.assertRedirects(response, reverse('purchase_pages:purchase-detail', args=[order.pk]))
        self.assertEqual(TaxDocument.objects.get(purchase=order).base_tax, 30)
        self.assertEqual(PurchasePayment.objects.count(), 1)
        self.assertEqual(Stock.objects.get().quantity, 2)

    def test_government_deposit_posts_one_outflow_and_keeps_a_searchable_reference(self):
        url = reverse('tax_management:resource', args=['deposits'])
        payload = {'period': self.period.pk, 'kind': 'vat', 'paid_on': str(self.today), 'reference': 'TX-100',
                   'amount': '75.00', 'account': self.account.pk}
        deposited = self.client.post(url, payload, format='json')
        self.assertEqual(deposited.status_code, 201, deposited.data)
        self.assertEqual(self.client.post(url, payload, format='json').status_code, 400)
        transaction = AccountTransaction.objects.get()
        self.assertEqual((transaction.amount, transaction.balance_after), (75, 925))
        postings = self.client.get(reverse('accounting:account-statement', args=[self.account.pk]), {'q': 'TX-100'}).data
        self.assertEqual(postings['results'][0]['reference'], 'TX-100')

    def test_purchase_and_sale_reconcile_to_75_vat_and_close_with_filing_evidence(self):
        FinancialAccount.objects.filter(pk=self.account.pk).update(opening_balance=5000)
        Product.objects.filter(pk=self.product.pk).update(sale_price=1725)
        order = self.create_purchase()
        order.items.update(unit_price=500)
        saved = self.save_supplier_invoice(order, vat='150', total='1150', vds='0', tds='0')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.receive(order).status_code, 200)
        document = TaxDocument.objects.get(purchase=order)
        response = self.client.post(reverse('tax_management:credit', args=[document.pk]), {
            'period': self.period.pk, 'eligible': '150', 'claimed': '150', 'evidence_reference': 'Reviewed invoice',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.checkout(quantity=1)
        detail = reverse('tax_management:period', args=[self.period.pk])
        self.assertEqual(Decimal(self.client.get(detail).data['totals']['VAT payable']), 75)
        with patch('tax_management.services.operations.timezone.localdate', return_value=self.today + timedelta(days=1)):
            result = self.client.post(reverse('tax_management:period-action', args=[self.period.pk, 'close']), {})
            self.assertEqual(result.status_code, 200, result.data)
            result = self.client.post(reverse('tax_management:period-action', args=[self.period.pk, 'file']), {
                'filed_on': str(self.today), 'filing_reference': 'Filed-001',
            }, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.client.get(detail).data['filing_reference'], 'Filed-001')
        self.assertEqual(Decimal(self.client.get(detail).data['totals']['VAT payable']), 75)

    def test_role_on_a_different_warehouse_cannot_read_or_verify_tax_document(self):
        order = self.create_purchase()
        self.assertEqual(self.save_supplier_invoice(order).status_code, 200)
        self.assertEqual(self.receive(order).status_code, 200)
        document = TaxDocument.objects.get()
        branch = WareHouse.objects.create(name='Unrelated', address='Somewhere', phone='2')
        operator = get_user_model().objects.create_user(username='other-warehouse')
        role = assign_warehouse_role(operator, warehouse=branch).role
        role.permissions.add(*Permission.objects.filter(content_type__app_label='tax_management', codename__in=(
            'view_taxdocument', 'add_inputtaxcredit', 'view_taxperiod',
        )))
        self.client.force_login(operator)
        self.assertEqual(self.client.get(reverse('tax_management:documents')).data['count'], 0)
        self.assertEqual(self.client.get(reverse('tax_management:document', args=[document.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('tax_management:credit', args=[document.pk]), {}).status_code, 404)
        self.assertEqual(self.client.get(reverse('tax_management:period', args=[self.period.pk])).status_code, 404)
