from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from audit_log.models import AuditLog
from inventory.models import Product, UnitOfMeasure
from purchase.services.returns import deduct_stock as deduct_purchase_return_stock
from warehouse.models import Stock, WareHouse
from warehouse.services import deduct_stock


class StockDeductionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username='stock-deduction-actor')
        cls.warehouse = WareHouse.objects.create(name='Main stock room', address='Main', phone='1')
        unit = UnitOfMeasure.objects.create(name='Pieces', code='STOCK-PCS')
        cls.product = Product.objects.create(sku='FIRST-STOCK', name='First product', unit=unit, currency_id='BDT')
        cls.stock = Stock.objects.create(warehouse=cls.warehouse, product=cls.product, quantity=Decimal('2.250000'))

    def stock_events(self):
        return AuditLog.objects.filter(resource='warehouse.stock', action='stock_changed',
                                       warehouse_id=self.warehouse.pk).order_by('pk')

    def test_deducts_fractional_and_exact_balances_in_product_order_and_audits_once(self):
        other_product = Product.objects.create(sku='SECOND-STOCK', name='Second product', unit=self.product.unit,
                                               currency_id='BDT')
        other_stock = Stock.objects.create(warehouse=self.warehouse, product=other_product, quantity=1)
        now = timezone.now()
        quantities = {other_product.pk: Decimal('1'), self.product.pk: Decimal('0.250001')}
        products = {self.product.pk: self.product, other_product.pk: other_product}
        with transaction.atomic():
            deduct_stock(self.warehouse, quantities, products, self.actor, now)
        self.stock.refresh_from_db()
        other_stock.refresh_from_db()
        self.assertEqual((self.stock.quantity, other_stock.quantity), (Decimal('1.999999'), Decimal('0')))
        self.assertEqual(self.stock.updated_at, now)
        self.assertEqual(self.stock.modified_by, self.actor.get_username())
        self.assertEqual(list(self.stock_events().values_list('object_id', 'actor')), [
            (str(self.stock.pk), self.actor.get_username()), (str(other_stock.pk), self.actor.get_username()),
        ])

    def test_missing_and_insufficient_stock_keep_each_error_message(self):
        empty_warehouse = WareHouse.objects.create(name='Empty stock room', address='Other', phone='2')
        for warehouse in (self.warehouse, empty_warehouse):
            cases = (
                (deduct_stock, f'Insufficient stock for FIRST-STOCK in {warehouse.name}.'),
                (deduct_purchase_return_stock, 'Insufficient stock for First product in the receiving warehouse.'),
            )
            for deduct, message in cases:
                with self.subTest(warehouse=warehouse.name, message=message):
                    with self.assertRaises(ValidationError) as caught, transaction.atomic():
                        deduct(warehouse, {self.product.pk: Decimal('3')}, {self.product.pk: self.product},
                               self.actor, timezone.now())
                    self.assertEqual(caught.exception.detail, {'quantity': message})

    def test_guarded_update_rejects_a_stale_balance_and_keeps_each_error_message(self):
        self.stock.quantity = Decimal('3')
        cases = (
            (deduct_stock, 'Insufficient stock for FIRST-STOCK.'),
            (deduct_purchase_return_stock, 'Insufficient stock for First product in the receiving warehouse.'),
        )
        with patch.object(Stock.objects, 'select_for_update') as select:
            select.return_value.filter.return_value.first.return_value = self.stock
            for deduct, message in cases:
                with self.subTest(message=message):
                    with self.assertRaises(ValidationError) as caught, transaction.atomic():
                        deduct(self.warehouse, {self.product.pk: Decimal('3')}, {self.product.pk: self.product},
                               self.actor, timezone.now())
                    self.assertEqual(caught.exception.detail, {'quantity': message})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('2.250000'))
        self.assertFalse(self.stock_events().exists())

    def test_inexact_storage_rolls_back_the_deduction_and_audit(self):
        cases = (
            (deduct_stock, 'The database cannot store this resulting stock quantity accurately.'),
            (deduct_purchase_return_stock, 'The database cannot store the resulting stock quantity accurately.'),
        )

        def refresh_inexact_quantity(stock, *, fields):
            stock.quantity = Decimal('1.250001')

        for deduct, message in cases:
            with self.subTest(message=message):
                with patch.object(Stock, 'refresh_from_db', autospec=True, side_effect=refresh_inexact_quantity):
                    with self.assertRaises(ValidationError) as caught, transaction.atomic():
                        deduct(self.warehouse, {self.product.pk: Decimal('1')}, {self.product.pk: self.product},
                               self.actor, timezone.now())
                self.assertEqual(caught.exception.detail, {'quantity': message})
                self.stock.refresh_from_db()
                self.assertEqual(self.stock.quantity, Decimal('2.250000'))
                self.assertFalse(self.stock_events().exists())
