from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from time import sleep
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import OperationalError, close_old_connections, connections
from django.test import TransactionTestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from accounting.models import FinancialAccount
from audit_log.models import AuditLog
from audit_log.services.services import visible_logs
from common.models import ProductStatus
from inventory.models import (
    RAW_MATERIAL_TYPE,
    Currency,
    Product,
    ProductCategory,
    ProductType,
    UnitOfMeasure,
)
from people.models import Party
from purchase.models import PurchaseOrder
from purchase.services import receive_purchase
from sale.models import SalesOrder
from sale.services import complete_sale
from warehouse.models import Stock, WareHouse
from warehouse.tests.helpers import assign_warehouse_role

from .models import BOMComponent, BillOfMaterials, ProductionOrder, RawMaterial
from .services import ProductionBusy, complete_production


# Raw material management
class RawMaterialCRUDTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.main = WareHouse.objects.create(name='Main')
        cls.branch = WareHouse.objects.create(name='Branch')
        cls.unit = UnitOfMeasure.objects.create(name='Kilogram', code='KG')
        cls.user = get_user_model().objects.create_user(username='material-clerk')
        cls.scope = assign_warehouse_role(cls.user, warehouse=cls.main)
        cls.permissions = Permission.objects.filter(content_type__app_label='raw_material', content_type__model='rawmaterial')
        cls.scope.role.permissions.set(cls.permissions)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse('raw_material:material-list')
        self.payload = {'sku': 'RM-0001', 'name': 'Steel', 'unit': self.unit.pk, 'currency': 'BDT',
                        'cost_price': '92.50', 'reorder_level': '25.500', 'attributes': {'grade': 'SPCC'}}

    def create_material(self):
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['raw_material']

    def test_crud_uses_existing_product_stock_and_branch_scoped_audit(self):
        record = self.create_material()
        pk = record['id']
        detail = reverse('raw_material:material-detail', args=[pk])
        self.assertEqual(record['warehouse'], self.main.pk)
        self.assertEqual(record['product_type'], RAW_MATERIAL_TYPE)
        self.assertEqual(record['quantity'], '0.000000')
        self.assertEqual(record['create_by'], self.user.username)
        self.assertEqual(RawMaterial.objects.get(pk=pk).create_by, self.user.username)
        Stock.objects.create(product_id=pk, warehouse=self.main, quantity='22.57')
        Stock.objects.create(product_id=pk, warehouse=self.branch, quantity='500')
        response = self.client.get(self.url, {'q': '0001'})
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['quantity'], '22.570000')
        self.assertTrue(response.data['results'][0]['low_stock'])

        update = reverse('raw_material:material-update', args=[pk])
        response = self.client.patch(update, {'name': 'Steel sheet', 'reorder_level': None}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['reorder_level'])
        self.assertFalse(response.data['low_stock'])
        self.assertEqual(RawMaterial.objects.get(pk=pk).modified_by, self.user.username)
        self.assertEqual(self.client.delete(detail).status_code, 409)
        Stock.objects.filter(product_id=pk).delete()
        self.assertEqual(self.client.delete(detail).status_code, 204)
        self.assertFalse(Product.objects.filter(pk=pk).exists())
        events = AuditLog.objects.filter(object_id=str(pk), reference='RM-0001')
        self.assertEqual(set(events.values_list('resource', flat=True)), {'raw_material.rawmaterial'})
        self.assertEqual(set(events.values_list('action', flat=True)), {'created', 'updated', 'deleted'})
        self.assertEqual(visible_logs(events, self.user).count(), 3)

    def test_branch_scope_applies_to_pages_choices_and_direct_writes(self):
        record = self.create_material()
        pk = record['id']
        detail = reverse('raw_material:material-detail', args=[pk])
        detail_page = reverse('raw_material_pages:material-detail', args=[pk])
        edit = reverse('raw_material_pages:edit-material', args=[pk])
        options = reverse('raw_material:material-options')
        list_page = reverse('raw_material_pages:material-list')
        response = self.client.get(list_page)
        self.assertContains(response, 'Raw material list')
        self.assertContains(response, 'Add raw material')
        response = self.client.get(detail_page)
        self.assertContains(response, f'data-api-url="{detail}"')
        self.assertContains(response, f'href="{edit}"')
        self.assertContains(self.client.get(edit), 'data-locked="true"')
        self.assertEqual(self.client.get(options).data['warehouse'], [{'value': self.main.pk, 'label': 'Main'}])
        self.assertEqual(self.client.post(self.url, {**self.payload, 'sku': 'RM-X', 'warehouse': self.branch.pk},
                                          format='json').status_code, 403)
        self.assertEqual(self.client.patch(detail, {'warehouse': self.branch.pk}, format='json').status_code, 403)

        self.scope.warehouse = self.branch
        self.scope.save()
        self.assertEqual(self.client.get(self.url, {'q': 'Steel'}).data['count'], 0)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(detail_page).status_code, 404)
        self.assertEqual(self.client.patch(detail, {'name': 'Hidden'}, format='json').status_code, 404)
        self.assertEqual(self.client.delete(detail).status_code, 404)
        self.assertEqual(self.client.get(edit).status_code, 404)
        self.assertEqual(self.client.get(reverse('raw_material:material-edit-options', args=[pk])).status_code, 404)
        self.assertFalse(visible_logs(AuditLog.objects.filter(resource='raw_material.rawmaterial'), self.user).exists())

        self.scope.warehouse = None
        self.scope.save()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(list_page).status_code, 403)
        self.assertEqual(self.client.get(detail_page).status_code, 403)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'raw-material-submenu')

    def test_view_only_role_gets_product_style_view_action_and_material_details(self):
        self.payload['category'] = ProductCategory.objects.create(name='Metals', code='METALS').pk
        self.payload['supplier'] = Party.objects.create(name='Steel supplier', code='STEEL', is_supplier=True).pk
        record = self.create_material()
        self.scope.role.permissions.set([self.permissions.get(codename='view_rawmaterial')])
        details_template = reverse('raw_material_pages:material-detail', args=[0])
        listing = self.client.get(reverse('raw_material_pages:material-list'))
        self.assertContains(listing, f'data-view-url-template="{details_template}"')
        self.assertEqual(listing.context['columns'][-1]['key'], 'actions')
        self.assertNotIn('edit_url_template', listing.context)
        self.assertNotIn('delete_url_template', listing.context)

        page = self.client.get(reverse('raw_material_pages:material-detail', args=[record['id']]))
        self.assertContains(page, 'Warehouse stock')
        self.assertContains(page, 'raw_material/js/material_detail.js')
        self.assertNotContains(page, 'Edit raw material')
        data = self.client.get(reverse('raw_material:material-detail', args=[record['id']])).data
        self.assertEqual(data['category_name'], 'Metals')
        self.assertEqual(data['supplier_name'], 'Steel supplier')
        self.assertEqual(data['unit_name'], 'Kilogram')
        self.assertEqual(data['quantity'], '0.000000')

    def test_all_branch_selection_and_standard_catalog_cannot_bypass_raw_material_permissions(self):
        self.scope.warehouse = None
        self.scope.all_warehouses = True
        self.scope.save()
        self.assertEqual(self.client.post(self.url, self.payload, format='json').status_code, 400)
        self.payload['warehouse'] = self.main.pk
        record = self.create_material()
        detail = reverse('raw_material:material-detail', args=[record['id']])
        self.branch.is_active = False
        self.branch.save(update_fields=['is_active'])
        self.assertEqual(self.client.patch(detail, {'warehouse': self.branch.pk}, format='json').status_code, 400)
        self.branch.is_active = True
        self.branch.save(update_fields=['is_active'])
        self.assertContains(self.client.get(reverse('raw_material_pages:edit-material', args=[record['id']])),
                            'Use a warehouse transfer to move existing stock.')
        Stock.objects.create(warehouse=self.main, product_id=record['id'], quantity='10')
        response = self.client.patch(detail, {'warehouse': self.branch.pk, 'sku': record['sku']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['warehouse'], self.branch.pk)
        self.assertEqual(response.data['quantity'], '0.000000')
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=record['id']).quantity, 10)
        self.scope.role.permissions.set([self.permissions.get(codename='view_rawmaterial')])
        self.user.user_permissions.add(self.permissions.get(codename='add_rawmaterial'))
        response = self.client.get(reverse('raw_material_pages:material-list'))
        self.assertContains(response, 'Raw material list')
        self.assertNotContains(response, 'Add raw material')
        self.assertEqual(self.client.post(self.url, self.payload, format='json').status_code, 403)

        self.user.user_permissions.add(*Permission.objects.filter(content_type__app_label='inventory',
                                                                    content_type__model='product'))
        product_url = reverse('inventory:product-detail', args=[record['id']])
        self.assertEqual(self.client.get(product_url).status_code, 404)
        self.assertEqual(self.client.patch(product_url, {'name': 'Bypass'}, format='json').status_code, 404)
        product_list = reverse('inventory:product-list')
        payload = {'name': 'Bypass', 'sku': 'BYPASS', 'currency': 'BDT', 'unit': self.unit.pk,
                   'product_type': RAW_MATERIAL_TYPE}
        self.assertEqual(self.client.post(product_list, payload, format='json').status_code, 400)


# Manufacturing workflows
class ManufacturingFlowTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.main = WareHouse.objects.create(name='Main Factory', code='MAIN')
        cls.branch = WareHouse.objects.create(name='Remote Branch', code='BR2')
        cls.currency, _ = Currency.objects.get_or_create(
            code='BDT', defaults={'name': 'Taka', 'exchange_rate': Decimal('1')},
        )
        cls.goods_type, _ = ProductType.objects.get_or_create(code='goods', defaults={'name': 'Goods'})
        cls.rm_type, _ = ProductType.objects.get_or_create(code='raw-material', defaults={'name': 'Raw Material'})

        cls.pcs, _ = UnitOfMeasure.objects.get_or_create(code='PCS', defaults={'name': 'Pieces'})
        cls.meter, _ = UnitOfMeasure.objects.get_or_create(code='M', defaults={'name': 'Meter'})
        cls.kg, _ = UnitOfMeasure.objects.get_or_create(code='KG', defaults={'name': 'Kilogram'})
        cls.gram = UnitOfMeasure.objects.create(
            name='Gram', code='G', base_unit=cls.kg, conversion_factor=Decimal('0.001000'),
        )

        cls.bank = FinancialAccount.objects.create(
            name='Factory Cash', type='cash', warehouse=cls.main, opening_balance=Decimal('100000.0000'),
        )

        cls.user = get_user_model().objects.create_user(username='mfg-manager')
        cls.scope = assign_warehouse_role(cls.user, warehouse=cls.main)
        cls.scope.role.permissions.set(
            Permission.objects.filter(
                content_type__app_label__in=['raw_material', 'inventory', 'manufacturing', 'purchase', 'sale', 'warehouse'],
            ),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def _create_raw_material(self, sku, name, unit):
        response = self.client.post(reverse('raw_material:material-list'), {
            'sku': sku, 'name': name, 'unit': unit.pk, 'currency': 'BDT', 'cost_price': '10.00',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['raw_material']

    def test_full_seven_step_manufacturing_to_sales_flow(self):
        # 1. Raw Material Add (no stock yet)
        fabric = self._create_raw_material('RM-FAB', 'Cotton Fabric', self.meter)
        thread = self._create_raw_material('RM-THR', 'Sewing Thread', self.kg)
        button = self._create_raw_material('RM-BTN', 'Button', self.pcs)
        for mat in (fabric, thread, button):
            self.assertEqual(mat['quantity'], '0.000000')
            self.assertFalse(Stock.objects.filter(warehouse=self.main, product_id=mat['id']).exists())

        # 2. Raw Material Purchase & Receive (200 m fabric, 5 kg thread, 1000 buttons)
        po = PurchaseOrder.objects.create(
            warehouse=self.main, payment_account=self.bank, currency=self.currency, exchange_rate=Decimal('1'),
        )
        po.items.create(line_number=1, product_id=fabric['id'], unit=self.meter, quantity=Decimal('200'), unit_price=Decimal('50'))
        po.items.create(line_number=2, product_id=thread['id'], unit=self.kg, quantity=Decimal('5'), unit_price=Decimal('100'))
        po.items.create(line_number=3, product_id=button['id'], unit=self.pcs, quantity=Decimal('1000'), unit_price=Decimal('1'))
        receive_purchase(self.user, po.pk)
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=fabric['id']).quantity, Decimal('200'))
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=thread['id']).quantity, Decimal('5'))
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=button['id']).quantity, Decimal('1000'))

        # 3. Finished Product Add + Variants (Classic T-Shirt -> Black / M, Black / L)
        parent_resp = self.client.post(reverse('inventory:product-list'), {
            'sku': 'TSHIRT', 'name': 'Classic T-Shirt', 'unit': self.pcs.pk, 'currency': 'BDT',
            'is_in_house_production': True, 'sale_price': '250.00',
        }, format='json')
        self.assertEqual(parent_resp.status_code, 201, parent_resp.data)
        parent_id = parent_resp.data['product']['id']

        black_m = self.client.post(reverse('inventory:product-list'), {
            'sku': 'TSHIRT-BLK-M', 'name': 'Classic T-Shirt - Black / M', 'unit': self.pcs.pk, 'currency': 'BDT',
            'variant_of': parent_id, 'attributes': {'color': 'Black', 'size': 'M'},
            'is_in_house_production': True, 'sale_price': '250.00',
        }, format='json')
        self.assertEqual(black_m.status_code, 201, black_m.data)
        black_m_id = black_m.data['product']['id']

        black_l = self.client.post(reverse('inventory:product-list'), {
            'sku': 'TSHIRT-BLK-L', 'name': 'Classic T-Shirt - Black / L', 'unit': self.pcs.pk, 'currency': 'BDT',
            'variant_of': parent_id, 'attributes': {'color': 'Black', 'size': 'L'},
            'is_in_house_production': True, 'sale_price': '250.00',
        }, format='json')
        self.assertEqual(black_l.status_code, 201, black_l.data)
        black_l_id = black_l.data['product']['id']

        # Parent container with variants is excluded from BOM options and rejected directly
        bom_options = self.client.get(reverse('raw_material:bom-options')).data
        finished_ids = {item['value'] for item in bom_options['finished_product']}
        self.assertIn(black_m_id, finished_ids)
        self.assertIn(black_l_id, finished_ids)
        self.assertNotIn(parent_id, finished_ids)

        bad_bom = self.client.post(reverse('raw_material:bom-list'), {
            'bom_code': 'BOM-BAD-PARENT', 'name': 'Invalid Parent BOM',
            'finished_product': parent_id, 'base_output_qty': '1',
            'components': [{'line_number': 1, 'raw_material': fabric['id'], 'unit': self.meter.pk, 'qty_per_base_output': '1.5'}],
        }, format='json')
        self.assertEqual(bad_bom.status_code, 400)
        self.assertIn('finished_product', bad_bom.data['errors'])

        # 4. Create BOM for Black / M (1.5 m fabric, 20 g thread, 6 pcs buttons) — does not change stock
        bom_resp = self.client.post(reverse('raw_material:bom-list'), {
            'bom_code': 'BOM-TSHIRT-BLK-M',
            'name': 'Classic T-Shirt Black / M Recipe',
            'finished_product': black_m_id,
            'base_output_qty': '1',
            'components': [
                {'line_number': 1, 'raw_material': fabric['id'], 'unit': self.meter.pk, 'qty_per_base_output': '1.5',
                 'wastage_percent': '0', 'quantity_basis': 'net', 'issue_multiple': '0'},
                {'line_number': 2, 'raw_material': thread['id'], 'unit': self.gram.pk, 'qty_per_base_output': '20',
                 'wastage_percent': '0', 'quantity_basis': 'net', 'issue_multiple': '0'},
                {'line_number': 3, 'raw_material': button['id'], 'unit': self.pcs.pk, 'qty_per_base_output': '6',
                 'wastage_percent': '0', 'quantity_basis': 'net', 'issue_multiple': '0'},
            ],
        }, format='json')
        self.assertEqual(bom_resp.status_code, 201, bom_resp.data)
        bom_id = bom_resp.data['bom']['id']
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=fabric['id']).quantity, Decimal('200'))

        # 5. Create Production Order (50 Black / M) — calculates requirements & checks stock, no deduction yet
        preview = self.client.get(reverse('raw_material:bom-preview'), {
            'bom': bom_id, 'output_qty': '50', 'warehouse': self.main.pk,
        }).data
        self.assertTrue(preview['all_sufficient'])
        self.assertEqual(
            [(r['raw_material'], r['planned_qty'], r['required_stock_qty']) for r in preview['requirements']],
            [
                (fabric['id'], '75.000000', '75.000000'),
                (thread['id'], '1000.000000', '1.000000'),
                (button['id'], '300.000000', '300.000000'),
            ],
        )

        mo_resp = self.client.post(reverse('raw_material:production-list'), {
            'warehouse': self.main.pk, 'bom': bom_id, 'planned_qty': '50',
        }, format='json')
        self.assertEqual(mo_resp.status_code, 201, mo_resp.data)
        mo_id = mo_resp.data['production_order']['id']
        mo_detail = self.client.get(reverse('raw_material:production-detail', args=[mo_id])).data
        self.assertTrue(mo_detail['material_availability']['all_sufficient'])
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=fabric['id']).quantity, Decimal('200'))
        self.assertFalse(Stock.objects.filter(warehouse=self.main, product_id=black_m_id).exists())

        # Deleting an in-use BOM returns 409 record_in_use
        del_bom = self.client.delete(reverse('raw_material:bom-detail', args=[bom_id]))
        self.assertEqual(del_bom.status_code, 409)
        self.assertEqual(del_bom.json()['code'], 'record_in_use')

        # 6. Production Complete (confirm material used & 48 good shirts produced)
        line_ids = {line['raw_material']: line['id'] for line in mo_detail['material_availability']['lines']}
        complete_resp = self.client.post(reverse('raw_material:production-complete'), {
            'production_order_id': mo_id,
            'is_completed': True,
            'actual_good_qty': '48',
            'materials': [
                {'id': line_ids[fabric['id']], 'actual_qty': '75'},
                {'id': line_ids[thread['id']], 'actual_qty': '1000'},
                {'id': line_ids[button['id']], 'actual_qty': '300'},
            ],
        }, format='json')
        self.assertEqual(complete_resp.status_code, 200, complete_resp.data)
        self.assertTrue(complete_resp.data['completed_now'])

        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=fabric['id']).quantity, Decimal('125'))
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=thread['id']).quantity, Decimal('4'))
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=button['id']).quantity, Decimal('700'))
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=black_m_id).quantity, Decimal('48'))
        self.assertFalse(Stock.objects.filter(warehouse=self.main, product_id=black_l_id).exists())

        # Completed order is read-only (409) and idempotent on repeat completion
        self.assertEqual(self.client.patch(reverse('raw_material:production-detail', args=[mo_id]), {'notes': 'edit'}, format='json').status_code, 409)
        self.assertEqual(self.client.delete(reverse('raw_material:production-detail', args=[mo_id])).status_code, 409)
        repeat = self.client.post(reverse('raw_material:production-complete'), {
            'production_order_id': mo_id, 'is_completed': True,
        }, format='json')
        self.assertEqual(repeat.status_code, 200)
        self.assertFalse(repeat.data['completed_now'])
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=black_m_id).quantity, Decimal('48'))

        # 7. Sales: sell 10 Black / M shirts -> finished variant drops to 38, raw materials unchanged
        so = SalesOrder.objects.create(
            warehouse=self.main, payment_account=self.bank, currency=self.currency, exchange_rate=Decimal('1'),
        )
        so.items.create(line_number=1, product_id=black_m_id, unit=self.pcs, quantity=Decimal('10'), unit_price=Decimal('250'))
        complete_sale(self.user, so.pk)
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=black_m_id).quantity, Decimal('38'))
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=fabric['id']).quantity, Decimal('125'))
        self.assertTrue(AuditLog.objects.filter(resource='raw_material.productionorder', action='completed').exists())

    def test_bom_calculation_net_gross_and_issue_multiple(self):
        fabric = self._create_raw_material('RM-CALC', 'Fabric', self.meter)
        shirt = Product.objects.create(
            sku='SHIRT-CALC', name='Calc Shirt', unit=self.pcs, currency=self.currency, is_in_house_production=True,
        )
        bom = BillOfMaterials.objects.create(
            bom_code='BOM-CALC', name='Calc BOM', finished_product=shirt, base_output_qty=Decimal('10'),
        )
        # Net: 10 * (1 + 10/100) = 11 -> rounded up to issue_multiple 5 = 15
        c_net = BOMComponent.objects.create(
            bom=bom, line_number=1, raw_material_id=fabric['id'], unit=self.meter,
            qty_per_base_output=Decimal('10'), wastage_percent=Decimal('10'),
            quantity_basis=BOMComponent.QuantityBasis.NET, issue_multiple=Decimal('5'),
        )
        issued, stock_qty = c_net.required_quantity(Decimal('10'))
        self.assertEqual((issued, stock_qty), (Decimal('15.000000'), Decimal('15.000000')))

        # Gross: 9 / (1 - 10/100) = 10 -> no multiple = 10
        c_net.wastage_percent = Decimal('10')
        c_net.qty_per_base_output = Decimal('9')
        c_net.quantity_basis = BOMComponent.QuantityBasis.GROSS
        c_net.issue_multiple = Decimal('0')
        c_net.save()
        issued, _ = c_net.required_quantity(Decimal('10'))
        self.assertEqual(issued, Decimal('10.000000'))

        # Gross with 100% wastage must be rejected
        bad = self.client.post(reverse('raw_material:bom-list'), {
            'bom_code': 'BOM-GROSS-100', 'name': 'Bad Gross', 'finished_product': shirt.pk, 'base_output_qty': '1',
            'components': [{'line_number': 1, 'raw_material': fabric['id'], 'unit': self.meter.pk,
                            'qty_per_base_output': '1', 'wastage_percent': '100', 'quantity_basis': 'gross'}],
        }, format='json')
        self.assertEqual(bad.status_code, 400)

    def test_shortage_rolls_back_completion_and_pages_render(self):
        fabric = self._create_raw_material('RM-SHORT', 'Short Fabric', self.meter)
        shirt = Product.objects.create(
            sku='SHIRT-SHORT', name='Short Shirt', unit=self.pcs, currency=self.currency, is_in_house_production=True,
        )
        bom = BillOfMaterials.objects.create(bom_code='BOM-SHORT', name='Short BOM', finished_product=shirt)
        BOMComponent.objects.create(
            bom=bom, line_number=1, raw_material_id=fabric['id'], unit=self.meter, qty_per_base_output=Decimal('2'),
        )
        Stock.objects.create(warehouse=self.main, product_id=fabric['id'], quantity=Decimal('5'))
        mo_resp = self.client.post(reverse('raw_material:production-list'), {
            'warehouse': self.main.pk, 'bom': bom.pk, 'planned_qty': '4',
        }, format='json')
        self.assertEqual(mo_resp.status_code, 201)
        mo_id = mo_resp.data['production_order']['id']

        fail = self.client.post(reverse('raw_material:production-complete'), {
            'production_order_id': mo_id, 'is_completed': True,
        }, format='json')
        self.assertEqual(fail.status_code, 400)
        self.assertIn('quantity', fail.data['errors'])
        self.assertFalse(ProductionOrder.objects.get(pk=mo_id).is_completed)
        self.assertEqual(Stock.objects.get(warehouse=self.main, product_id=fabric['id']).quantity, Decimal('5'))
        self.assertFalse(Stock.objects.filter(warehouse=self.main, product_id=shirt.pk).exists())

        # Branch isolation: order in another warehouse is hidden (404)
        other_mo = ProductionOrder.objects.create(
            warehouse=self.branch, bom=bom, finished_product=shirt, planned_qty=Decimal('1'),
        )
        self.assertEqual(self.client.get(reverse('raw_material:production-detail', args=[other_mo.pk])).status_code, 404)

        # Frontend pages render cleanly with sidebar navigation
        for url in (
            reverse('raw_material_pages:bom-list'),
            reverse('raw_material_pages:create-bom'),
            reverse('raw_material_pages:bom-detail', args=[bom.pk]),
            reverse('raw_material_pages:edit-bom', args=[bom.pk]),
            reverse('raw_material_pages:production-list'),
            reverse('raw_material_pages:create-production'),
            reverse('raw_material_pages:production-detail', args=[mo_id]),
            reverse('raw_material_pages:edit-production', args=[mo_id]),
        ):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200, url)
            self.assertContains(page, 'Raw materials')

        # OperationalError maps to 409 production_busy
        with patch('raw_material.services.services.lock_warehouse_scope', side_effect=OperationalError('database is locked')):
            busy = self.client.post(reverse('raw_material:production-complete'), {
                'production_order_id': mo_id, 'is_completed': True,
            }, format='json')
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.data['code'], 'production_busy')


# Production concurrency
class ProductionConcurrencyTests(TransactionTestCase):
    def test_simultaneous_completion_updates_stock_once(self):
        actor = get_user_model().objects.create_superuser(username='mfg-race', email='race@example.com')
        currency, _ = Currency.objects.get_or_create(code='BDT', defaults={'name': 'Taka', 'exchange_rate': 1})
        ProductStatus.objects.get_or_create(code='draft', defaults={'name': 'Draft'})
        ProductType.objects.get_or_create(code='goods', defaults={'name': 'Goods'})
        ProductType.objects.get_or_create(code='raw-material', defaults={'name': 'Raw Material'})
        warehouse = WareHouse.objects.create(name='Race Factory')
        unit = UnitOfMeasure.objects.create(name='Pieces', code='MFG-RACE-PCS')
        rm = Product.objects.create(
            sku='RM-RACE', name='Race Material', unit=unit, currency=currency, product_type_id='raw-material',
        )
        shirt = Product.objects.create(
            sku='FG-RACE', name='Race Shirt', unit=unit, currency=currency, is_in_house_production=True,
        )
        Stock.objects.create(warehouse=warehouse, product=rm, quantity=Decimal('10'))
        bom = BillOfMaterials.objects.create(bom_code='BOM-RACE', name='Race BOM', finished_product=shirt)
        BOMComponent.objects.create(bom=bom, line_number=1, raw_material=rm, unit=unit, qty_per_base_output=Decimal('2'))
        mo = ProductionOrder.objects.create(warehouse=warehouse, bom=bom, finished_product=shirt, planned_qty=Decimal('3'))
        mo.items.create(line_number=1, raw_material=rm, unit=unit, planned_qty=Decimal('6'))

        barrier = Barrier(2)

        def run():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                for attempt in range(20):
                    try:
                        return complete_production(actor, mo.pk)[1]
                    except ProductionBusy:
                        if attempt == 19:
                            raise
                        sleep(0.02)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run)
            second = pool.submit(run)
            self.assertEqual(sorted([first.result(), second.result()]), [False, True])

        self.assertEqual(Stock.objects.get(warehouse=warehouse, product=rm).quantity, Decimal('4'))
        self.assertEqual(Stock.objects.get(warehouse=warehouse, product=shirt).quantity, Decimal('3'))
