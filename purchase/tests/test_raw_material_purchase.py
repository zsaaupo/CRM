from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounting.models import FinancialAccount, PurchasePayment
from inventory.models import RAW_MATERIAL_TYPE, Product, UnitOfMeasure
from purchase.models import PurchaseOrder, PurchaseOrderItem
from raw_material.models import BOMComponent, BillOfMaterials
from raw_material.permissions import PRODUCTION_CREATE
from warehouse.models import Stock, WareHouse
from warehouse.tests.helpers import assign_warehouse_role


class RawMaterialPurchaseTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser(username='material-buyer')
        self.client = APIClient()
        self.client.force_login(self.actor)
        self.warehouse = WareHouse.objects.create(name='Production warehouse')
        self.branch = WareHouse.objects.create(name='Other warehouse')
        self.account = FinancialAccount.objects.create(
            name='Purchase bank', type='bank', opening_balance=1000, warehouse=self.warehouse,
        )
        self.unit = UnitOfMeasure.objects.create(code='MATERIAL-KG', name='Kilogram')
        self.material = Product.objects.create(
            name='Raw material', sku='INLINE-RAW', unit=self.unit, currency_id='BDT', product_type_id=RAW_MATERIAL_TYPE,
        )
        self.finished = Product.objects.create(
            name='Finished product', sku='INLINE-FINISHED', unit=self.unit, currency_id='BDT',
            is_in_house_production=True,
        )
        self.bom = BillOfMaterials.objects.create(name='Production BOM', finished_product=self.finished)
        BOMComponent.objects.create(
            bom=self.bom, line_number=1, raw_material=self.material, unit=self.unit, qty_per_base_output=10,
        )
        self.stock = Stock.objects.create(warehouse=self.warehouse, product=self.material, quantity=4)
        self.other_stock = Stock.objects.create(warehouse=self.branch, product=self.material, quantity=8)
        self.url = reverse('purchase:raw-material-receipt')
        self.payload = {
            'request_key': str(uuid4()),
            'warehouse': self.warehouse.pk,
            'payment_account': self.account.pk,
            'currency': 'BDT',
            'exchange_rate': '1',
            'items': [{
                'line_number': 1, 'product': self.material.pk, 'unit': self.unit.pk, 'quantity': '6', 'unit_price': '5',
            }],
        }

    def requirements(self):
        response = self.client.get(reverse('raw_material:bom-preview'), {
            'bom': self.bom.pk, 'output_qty': '1', 'warehouse': self.warehouse.pk,
        })
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['requirements'][0]

    def test_purchase_suggestion_rounds_fractional_stock_shortages_up(self):
        for required, shortage, suggested in [
            ('4', '0', '0'),
            ('4.1', '0.1', '1'),
            ('10', '6', '6'),
            ('45.708333', '41.708333', '42'),
        ]:
            with self.subTest(required=required):
                self.bom.components.update(qty_per_base_output=Decimal(required))
                requirement = self.requirements()
                self.assertEqual(Decimal(requirement['shortage_qty']), Decimal(shortage))
                self.assertEqual(Decimal(requirement['suggested_purchase_qty']), Decimal(suggested))

    def test_purchases_and_receives_material_and_a_retry_keeps_the_same_balance(self):
        self.assertEqual(Decimal(self.requirements()['shortage_qty']), 6)
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data['received_now'])
        purchase = PurchaseOrder.objects.get(pk=response.data['purchase_order']['id'])
        self.assertTrue(purchase.is_received)
        self.assertEqual(purchase.items.get().product_id, self.material.pk)
        self.assertEqual(PurchasePayment.objects.get(purchase_order=purchase).amount, 30)
        self.assertTrue(self.requirements()['is_sufficient'])

        retry = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data['purchase_order']['id'], purchase.pk)
        self.assertFalse(retry.data['received_now'])
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertEqual(PurchasePayment.objects.count(), 1)
        self.stock.refresh_from_db()
        self.other_stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 10)
        self.assertEqual(self.other_stock.quantity, 8)

    def test_failed_receipt_rolls_back_the_order_line_and_stock(self):
        with patch('purchase.services.services.post_received_purchase_payment',
                   side_effect=ValidationError({'payment_account': 'Payment could not post.'})):
            response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(PurchaseOrder.objects.exists())
        self.assertFalse(PurchaseOrderItem.objects.exists())
        self.assertFalse(PurchasePayment.objects.exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 4)
        retry = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(retry.status_code, 201, retry.data)

    def test_purchase_requires_one_raw_material(self):
        material = self.payload['items'][0]
        for items in ([], [{**material, 'product': self.finished.pk}], [material, {**material, 'line_number': 2}]):
            with self.subTest(items=items):
                response = self.client.post(self.url, {**self.payload, 'items': items}, format='json')
                self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_modal_and_endpoint_require_purchase_and_receipt_permissions(self):
        user = get_user_model().objects.create_user(username='restricted-material-buyer')
        role = assign_warehouse_role(user, warehouse=self.warehouse).role
        role.permissions.add(*Permission.objects.filter(
            content_type__app_label='raw_material', codename__in=[permission.split('.')[1] for permission in PRODUCTION_CREATE],
        ))
        role.permissions.add(*Permission.objects.filter(
            content_type__app_label='purchase', codename__in=('add_purchaseorder', 'add_purchaseorderitem'),
        ))
        self.client.force_login(user)
        page = reverse('raw_material_pages:create-production')
        self.assertNotContains(self.client.get(page), 'data-production-purchase-dialog')
        self.assertEqual(self.client.post(self.url, self.payload, format='json').status_code, 403)

        role.permissions.add(Permission.objects.get(
            content_type__app_label='purchase', codename='change_purchaseorder',
        ))
        response = self.client.get(page)
        self.assertContains(response, 'data-production-purchase-dialog')
        self.assertContains(response, 'id="material_purchase_warehouse"')
        denied = self.client.post(
            self.url, {**self.payload, 'warehouse': self.branch.pk}, format='json',
        )
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertFalse(PurchaseOrder.objects.exists())
        allowed = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(allowed.status_code, 201, allowed.data)
