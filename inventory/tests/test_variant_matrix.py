import json
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from accounting.models import FinancialAccount
from inventory.models import Product, UnitOfMeasure
from purchase.models import PurchaseOrder
from warehouse.models import Stock, WareHouse


class VariantMatrixTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username='variant-editor')
        self.client = APIClient()
        self.client.force_login(self.user)
        self.url = reverse('inventory:product-list')
        self.unit = UnitOfMeasure.objects.create(code='VAR-PCS', name='Pieces')
        self.warehouse = WareHouse.objects.create(name='Main')
        self.product = {
            'sku': '00001234', 'name': 'T-shirt', 'unit': self.unit.pk, 'currency': 'BDT',
            'cost_price': '100.00', 'sale_price': '150.00', 'status': 'active',
        }
        self.options = [
            {'id': 'color', 'name': 'Color', 'values': [{'id': 'red', 'label': 'Red'}, {'id': 'blue', 'label': 'Blue'}]},
            {'id': 'size', 'name': 'Size', 'values': [{'id': 's', 'label': 'S'}, {'id': 'm', 'label': 'M'}]},
        ]
        self.override = {
            'values': {'color': 'red', 'size': 's'}, 'manual_item_code': 'TS-RED-S',
            'additional_cost': '5.00', 'additional_price': '10.00',
        }

    def create_matrix(self, **changes):
        return self.client.post(self.url, {
            **self.product, 'has_variants': True, 'variant_options': self.options,
            'variant_overrides': [self.override], **changes,
        }, format='json')

    def edit_matrix(self, parent, **changes):
        return self.client.patch(reverse('inventory:product-update', args=[parent['id']]), {
            'variant_version': parent['variant_version'], **changes,
        }, format='json')

    def test_multipart_generates_four_children_and_materializes_effective_prices(self):
        response = self.client.post(self.url, {
            **self.product, 'has_variants': 'true', 'variant_options': json.dumps(self.options),
            'variant_overrides': json.dumps([self.override]),
        }, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        parent = response.data['product']
        self.assertEqual([row['label'] for row in parent['variants']], ['Red/S', 'Red/M', 'Blue/S', 'Blue/M'])
        self.assertEqual([row['sku'] for row in parent['variants']], [
            'TS-RED-S', 'Red/M-00001234', 'Blue/S-00001234', 'Blue/M-00001234',
        ])
        row = Product.objects.get(pk=parent['variants'][0]['id'])
        self.assertEqual(row.variant_of_id, parent['id'])
        self.assertEqual(row.cost_price, Decimal('105'))
        self.assertEqual(row.sale_price, Decimal('160'))
        self.assertEqual(row.attributes, {'Color': 'Red', 'Size': 'S'})
        self.assertEqual(row.status_id, 'active')

    def test_variant_images_follow_the_base_until_individually_overridden(self):
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))

        def photo(filename, color):
            data = BytesIO()
            Image.new('RGB', (2, 2), color).save(data, 'PNG')
            return SimpleUploadedFile(filename, data.getvalue(), content_type='image/png')

        created = self.client.post(self.url, {
            **self.product, 'has_variants': 'true', 'variant_options': json.dumps(self.options),
            'image': photo('base.png', 'white'),
        }, format='multipart')
        self.assertEqual(created.status_code, 201, created.data)
        parent = created.data['product']
        parent_id = parent['id']
        first, second = [row['id'] for row in parent['variants'][:2]]
        first_detail = reverse('inventory:product-detail', args=[first])
        second_detail = reverse('inventory:product-detail', args=[second])
        first_update = reverse('inventory:product-update', args=[first])
        parent_detail = reverse('inventory:product-detail', args=[parent_id])

        first_record = self.client.get(first_detail).data
        self.assertIsNone(first_record['image'])
        self.assertEqual(first_record['display_image'], parent['image'])
        self.assertEqual(first_record['base_image'], parent['image'])
        self.assertTrue(all(row['image'].endswith('/base.png') for row in parent['variants']))

        replaced = self.client.patch(first_update, {'image': photo('variant.png', 'red')}, format='multipart')
        self.assertEqual(replaced.status_code, 200, replaced.data)
        self.assertTrue(replaced.data['display_image'].endswith('/variant.png'))
        self.assertEqual(self.client.get(parent_detail).data['image'], parent['image'])
        self.assertEqual(self.client.get(second_detail).data['display_image'], parent['image'])

        changed_base = self.client.patch(reverse('inventory:product-update', args=[parent_id]), {
            'variant_version': parent['variant_version'], 'image': photo('new-base.png', 'blue'),
        }, format='multipart')
        self.assertEqual(changed_base.status_code, 200, changed_base.data)
        self.assertEqual(self.client.get(first_detail).data['display_image'], replaced.data['image'])
        self.assertEqual(self.client.get(second_detail).data['display_image'], changed_base.data['image'])
        for product_id in (first, second):
            Stock.objects.create(warehouse=self.warehouse, product_id=product_id, quantity=1)
        catalog = self.client.get(reverse('sale:pos-catalog'), {'warehouse': self.warehouse.pk})
        self.assertEqual(catalog.status_code, 200, catalog.data)
        images = {row['id']: row['image'] for row in catalog.data['results']}
        self.assertTrue(images[first].endswith('/variant.png'))
        self.assertTrue(images[second].endswith('/new-base.png'))
        listed = self.client.get(self.url)
        images = {row['id']: row['display_image'] for row in listed.data['results']}
        self.assertEqual(images[first], replaced.data['image'])
        self.assertEqual(images[second], changed_base.data['image'])

        reset = self.client.patch(first_update, {'image': None}, format='json')
        self.assertEqual(reset.status_code, 200, reset.data)
        self.assertIsNone(reset.data['image'])
        self.assertEqual(reset.data['display_image'], changed_base.data['image'])

    def test_regeneration_preserves_ids_stock_and_omitted_overrides(self):
        created = self.create_matrix()
        self.assertEqual(created.status_code, 201, created.data)
        parent = created.data['product']
        original = {row['label']: row for row in parent['variants']}
        Stock.objects.create(product_id=original['Red/S']['id'], warehouse=self.warehouse, quantity=3)
        self.options[1]['values'].append({'id': 'l', 'label': 'L'})
        self.options[0]['values'][0]['label'] = 'Ruby'
        changed = self.edit_matrix(parent, variant_options=list(reversed(self.options)), sku='NEW', sale_price='200')
        self.assertEqual(changed.status_code, 200, changed.data)
        rows = {row['label']: row for row in changed.data['variants']}
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows['S/Ruby']['id'], original['Red/S']['id'])
        self.assertEqual(rows['S/Ruby']['sku'], 'TS-RED-S')
        self.assertEqual(rows['S/Ruby']['sale_price'], '210.0000')
        self.assertEqual(rows['M/Ruby']['sku'], 'M/Ruby-NEW')
        self.assertEqual(changed.data['variant_stock'], '3')
        self.assertEqual(self.edit_matrix(parent, sale_price='250').status_code, 409)

    @override_settings(INVENTORY_VARIANT_LIMIT=4)
    def test_invalid_matrices_leave_no_partial_family(self):
        duplicate = {**self.override, 'manual_item_code': self.product['sku']}
        invalid_value = {**self.override, 'values': {'color': 'unknown', 'size': 's'}}
        bad_price = {**self.override, 'additional_price': '-151'}
        for override in [duplicate, invalid_value, bad_price]:
            with self.subTest(override=override):
                response = self.create_matrix(variant_overrides=[override])
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(Product.objects.exists())
        self.options[1]['values'].append({'id': 'l', 'label': 'L'})
        self.assertEqual(self.create_matrix().status_code, 400)
        self.assertFalse(Product.objects.exists())

    def test_removal_requires_zero_stock_and_keeps_child_id_when_reintroduced(self):
        created = self.create_matrix()
        self.assertEqual(created.status_code, 201, created.data)
        parent = created.data['product']
        child_id = parent['variants'][0]['id']
        stock = Stock.objects.create(product_id=child_id, warehouse=self.warehouse, quantity=1)
        red = self.options[0]['values'].pop(0)
        rejected = self.edit_matrix(parent, variant_options=self.options)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertFalse(Product.objects.get(pk=child_id).variant_retired)
        Stock.objects.filter(pk=stock.pk).update(quantity=0)
        retired = self.edit_matrix(parent, variant_options=self.options)
        self.assertEqual(retired.status_code, 200, retired.data)
        self.assertTrue(Product.objects.get(pk=child_id).variant_retired)
        self.options[0]['values'].insert(0, red)
        reused = self.edit_matrix(retired.data, variant_options=self.options)
        self.assertEqual(reused.status_code, 200, reused.data)
        self.assertEqual(reused.data['variants'][0]['id'], child_id)
        self.assertEqual(reused.data['variants'][0]['sku'], 'TS-RED-S')

    def test_purchase_rejects_parent_and_receives_against_the_selected_child(self):
        created = self.create_matrix()
        self.assertEqual(created.status_code, 201, created.data)
        parent = created.data['product']
        child = parent['variants'][0]
        payment_account = FinancialAccount.objects.create(name='Variant purchase bank', type='bank', opening_balance=1000)
        order = PurchaseOrder.objects.create(
            currency_id='BDT', exchange_rate=1, warehouse=self.warehouse, payment_account=payment_account,
        )
        line_url = reverse('purchase:purchase-order-item-list')
        line = {
            'purchase_order': order.pk, 'line_number': 1, 'unit': self.unit.pk, 'quantity': '2', 'unit_price': '105',
        }
        rejected = self.client.post(line_url, {**line, 'product': parent['id']}, format='json')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        accepted = self.client.post(line_url, {**line, 'product': child['id']}, format='json')
        self.assertEqual(accepted.status_code, 201, accepted.data)
        receipt = self.client.post(reverse('purchase:purchase-order-receive'), {
            'purchase_id': order.pk, 'is_received': True,
        }, format='json')
        self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(list(Stock.objects.values_list('product_id', 'quantity')), [(child['id'], Decimal('2'))])

    def test_pos_checkout_only_changes_the_selected_variant_and_warehouse(self):
        created = self.create_matrix()
        self.assertEqual(created.status_code, 201, created.data)
        parent = created.data['product']
        first, second = [row['id'] for row in parent['variants'][:2]]
        branch = WareHouse.objects.create(name='Branch')
        Stock.objects.create(warehouse=self.warehouse, product_id=first, quantity=2)
        Stock.objects.create(warehouse=self.warehouse, product_id=second, quantity=4)
        Stock.objects.create(warehouse=branch, product_id=first, quantity=3)
        till = FinancialAccount.objects.create(name='Variant till', type='cash', warehouse=self.warehouse)
        cart = {'warehouse': self.warehouse.pk, 'items': [{'product': parent['id'], 'quantity': '1'}]}
        quote_url = reverse('sale:pos-quote')
        self.assertEqual(self.client.post(quote_url, cart, format='json').status_code, 400)
        cart['items'][0]['product'] = first
        quote = self.client.post(quote_url, cart, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        checkout = self.client.post(reverse('sale:pos-checkout'), {
            'key': str(uuid4()), 'cart': cart, 'revision': 0, 'quote': quote.data['quote'],
            'tenders': [{'method': 'cash', 'account': till.pk, 'amount': '160'}],
        }, format='json')
        self.assertEqual(checkout.status_code, 200, checkout.data)
        self.assertEqual(Stock.objects.get(warehouse=self.warehouse, product_id=first).quantity, 1)
        self.assertEqual(Stock.objects.get(warehouse=self.warehouse, product_id=second).quantity, 4)
        self.assertEqual(Stock.objects.get(warehouse=branch, product_id=first).quantity, 3)

    def test_standalone_stays_sellable_and_stock_blocks_conversion(self):
        created = self.client.post(self.url, self.product, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        record = created.data['product']
        standalone = Product.objects.get(pk=record['id'])
        self.assertTrue(standalone.can_transact)
        self.assertFalse(standalone.variants.exists())
        Stock.objects.create(product=standalone, warehouse=self.warehouse, quantity=1)
        url = reverse('inventory:product-update', args=[standalone.pk])
        payload = {'has_variants': True, 'variant_options': self.options}
        self.assertEqual(self.client.patch(url, payload, format='json').status_code, 400)
        Stock.objects.filter(product=standalone).update(quantity=0)
        converted = self.client.patch(url, payload, format='json')
        self.assertEqual(converted.status_code, 200, converted.data)
        self.assertEqual(len(converted.data['variants']), 4)
