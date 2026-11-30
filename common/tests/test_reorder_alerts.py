from decimal import Decimal
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.urls import reverse
from rest_framework.test import APITestCase

from common.models import ProductReorderLevel
from inventory.models import RAW_MATERIAL_TYPE, Currency, Product, UnitOfMeasure
from raw_material.models import RawMaterial
from warehouse.models import Stock, WareHouse
from warehouse.tests.helpers import assign_warehouse_role


class ReorderAlertTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.main = WareHouse.objects.create(name='Main')
        cls.branch = WareHouse.objects.create(name='Branch')
        cls.unit = UnitOfMeasure.objects.create(name='Pieces', code='REORDER-PCS')
        currency, _ = Currency.objects.get_or_create(code='BDT', defaults={'name': 'Taka', 'exchange_rate': 1})
        cls.product = Product.objects.create(name='Finished item', sku='REORDER-GOODS', unit=cls.unit, currency=currency)
        item = Product.objects.create(name='Material', sku='REORDER-RM', product_type_id=RAW_MATERIAL_TYPE,
                                      unit=cls.unit, currency=currency)
        cls.material = RawMaterial.objects.create(product=item, warehouse=cls.main, reorder_level='4.5')
        cls.admin = get_user_model().objects.create_superuser(username='reorder-admin')
        cls.alerts_url = reverse('common:reorder-alert-list')
        cls.product_create_url = reverse('inventory:product-list')

    def level_url(self, warehouse, product=None):
        return reverse('inventory:product-reorder-level', args=[(product or self.product).pk, warehouse.pk])

    def test_alerts_require_product_stock_record_and_clear_after_restock(self):
        self.client.force_login(self.admin)
        Stock.objects.create(product=self.product, warehouse=self.main, quantity='8.125')
        Stock.objects.create(product=self.material.product, warehouse=self.branch, quantity=100)
        Stock.objects.create(product=self.material.product, warehouse=self.main, quantity='4.5')
        for warehouse, level in ((self.main, '8.125'), (self.branch, '0')):
            response = self.client.put(self.level_url(warehouse), {'reorder_level': level}, format='json')
            self.assertEqual(response.status_code, 200, response.data)

        # Branch has no Stock row for self.product yet, so it must not alert.
        response = self.client.get(self.alerts_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 2)
        self.assertEqual([row['warehouse_id'] for row in response.data['results']], [self.main.pk, self.main.pk])

        # Once a zero-quantity Stock record exists, branch alerts and sorts first.
        Stock.objects.create(product=self.product, warehouse=self.branch, quantity='0')
        response = self.client.get(self.alerts_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 3)
        branch, material, main = response.data['results']
        self.assertEqual((branch['warehouse_id'], branch['quantity']), (self.branch.pk, '0.000000'))
        self.assertEqual((main['warehouse_id'], main['quantity']), (self.main.pk, '8.125000'))
        self.assertEqual(material['detail_url'], reverse('raw_material_pages:material-detail', args=[self.material.pk]))
        self.assertEqual(main['detail_url'], reverse('inventory_pages:product-detail', args=[self.product.pk]))
        self.assertTrue(RawMaterial.objects.get(pk=self.material.pk).low_stock)

        Stock.objects.filter(warehouse=self.main, product=self.product).update(quantity='8.125001')
        Stock.objects.filter(warehouse=self.main, product=self.material.product).update(quantity='4.500001')
        self.assertFalse(RawMaterial.objects.get(pk=self.material.pk).low_stock)
        self.assertEqual(self.client.get(self.alerts_url).data['count'], 1)
        self.client.put(self.level_url(self.branch), {'reorder_level': None}, format='json')
        self.assertEqual(self.client.get(self.alerts_url).data['count'], 0)

    def test_alert_and_configuration_access_respect_role_and_warehouse(self):
        Stock.objects.create(product=self.product, warehouse=self.main, quantity='0')
        Stock.objects.create(product=self.product, warehouse=self.branch, quantity='0')
        self.product.reorder_levels.create(warehouse=self.main, reorder_level=2)
        self.product.reorder_levels.create(warehouse=self.branch, reorder_level=5)
        user = get_user_model().objects.create_user(username='reorder-clerk')
        access = assign_warehouse_role(user, warehouse=self.main)
        permissions = Permission.objects.filter(codename__in=['view_product', 'view_stock', 'view_rawmaterial'])
        access.role.permissions.set(permissions.exclude(codename='view_stock'))
        user.user_permissions.add(permissions.get(codename='view_stock'))
        self.client.force_login(user)

        response = self.client.get(self.alerts_url)
        self.assertEqual([row['item_type'] for row in response.data['results']], ['raw_material'])
        self.assertEqual(self.client.get(self.level_url(self.main)).status_code, 403)

        access.role.permissions.add(permissions.get(codename='view_stock'))
        response = self.client.get(self.alerts_url)
        self.assertEqual(response.data['count'], 2)
        self.assertTrue(all(row['warehouse_id'] == self.main.pk for row in response.data['results']))
        self.assertEqual(self.client.get(self.level_url(self.main)).data['reorder_level'], '2.000000')
        self.assertEqual(self.client.get(self.level_url(self.branch)).status_code, 404)
        self.assertEqual(self.client.put(self.level_url(self.main), {'reorder_level': 7}, format='json').status_code, 403)

        access.role.permissions.add(Permission.objects.get(content_type__app_label='inventory',
                                                           codename='change_product'))
        self.assertEqual(self.client.put(self.level_url(self.branch), {'reorder_level': 7}, format='json').status_code, 404)

    def test_levels_accept_blank_and_zero_and_reject_invalid_values(self):
        self.client.force_login(self.admin)
        url = self.level_url(self.main)
        self.assertIsNone(self.client.get(url).data['reorder_level'])
        self.assertEqual(self.client.put(url, {'reorder_level': 0}, format='json').status_code, 200)
        for payload in ({}, {'reorder_level': -1}, {'reorder_level': '1.1234567'}):
            self.assertEqual(self.client.put(url, payload, format='json').status_code, 400)
        self.assertEqual(self.client.get(url).data['reorder_level'], '0.000000')
        raw_url = self.level_url(self.main, self.material.product)
        self.assertEqual(self.client.put(raw_url, {'reorder_level': 5}, format='json').status_code, 404)

    def test_product_create_sets_per_warehouse_reorder_levels_with_scope_and_validation(self):
        base = {'name': 'New item', 'unit': self.unit.pk, 'currency': 'BDT'}
        user = get_user_model().objects.create_user(username='product-adder')
        access = assign_warehouse_role(user, warehouse=self.main)
        access.role.permissions.add(*Permission.objects.filter(
            content_type__app_label='inventory', codename__in=['view_product', 'add_product'],
        ))
        self.client.force_login(user)

        # Without warehouse.view_stock, creating without reorder levels works; sending reorder levels is denied.
        res = self.client.post(self.product_create_url, {**base, 'sku': 'ADD-NO-LEVEL'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        res = self.client.post(self.product_create_url, {
            **base, 'sku': 'ADD-DENIED',
            'reorder_levels': [{'warehouse': self.main.pk, 'reorder_level': '5'}],
        }, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertFalse(Product.objects.filter(sku='ADD-DENIED').exists())

        # With view_stock, main warehouse succeeds (multipart JSON string as sent by catalog_form.js), branch is 403.
        access.role.permissions.add(Permission.objects.get(content_type__app_label='warehouse', codename='view_stock'))
        res = self.client.post(self.product_create_url, {
            **base, 'sku': 'ADD-BRANCH-DENIED',
            'reorder_levels': [{'warehouse': self.branch.pk, 'reorder_level': '5'}],
        }, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertFalse(Product.objects.filter(sku='ADD-BRANCH-DENIED').exists())

        res = self.client.post(self.product_create_url, {
            **base, 'sku': 'ADD-MULTIPART',
            'reorder_levels': json.dumps([{'warehouse': self.main.pk, 'reorder_level': '0'}]),
        }, format='multipart')
        self.assertEqual(res.status_code, 201, res.data)
        created = Product.objects.get(sku='ADD-MULTIPART')
        self.assertEqual(created.reorder_levels.get(warehouse=self.main).reorder_level, Decimal('0'))

        # Admin can set multiple warehouses, skip blank entries, and invalid levels roll back atomically.
        self.client.force_login(self.admin)
        res = self.client.post(self.product_create_url, {
            **base, 'sku': 'ADD-MULTI',
            'reorder_levels': [
                {'warehouse': self.main.pk, 'reorder_level': '12.5'},
                {'warehouse': self.branch.pk, 'reorder_level': None},
            ],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        multi = Product.objects.get(sku='ADD-MULTI')
        self.assertEqual(list(ProductReorderLevel.objects.filter(product=multi).values_list('warehouse_id', 'reorder_level')),
                         [(self.main.pk, Decimal('12.500000'))])

        res = self.client.post(self.product_create_url, {
            **base, 'sku': 'ADD-INVALID',
            'reorder_levels': [{'warehouse': self.main.pk, 'reorder_level': '-1'}],
        }, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn(f'reorder_levels.{self.main.pk}', res.data['errors'])
        self.assertFalse(Product.objects.filter(sku='ADD-INVALID').exists())
