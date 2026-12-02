from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from inventory.models import Product, ProductCustomField, ProductCustomFieldValue, UnitOfMeasure


class ProductCustomFieldTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(username='custom-fields-admin')
        cls.editor = get_user_model().objects.create_user(username='custom-fields-editor')
        cls.editor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='inventory', codename__in=('view_product', 'change_product'),
        ))
        cls.unit = UnitOfMeasure.objects.create(name='Pieces', code='CF-PCS')

    def setUp(self):
        self.client = APIClient()
        self.client.force_login(self.admin)
        self.products = reverse('inventory:product-list')

    def definition(self, **changes):
        return {
            'key': 'finish',
            'label': 'Finish',
            'kind': 'select',
            'options_input': 'matte | Matte\ngloss | Gloss',
            'grid_span': 6,
            'required': 'on',
            'is_active': 'on',
            **changes,
        }

    def product_payload(self, **changes):
        return {
            'sku': 'CUSTOM-001', 'name': 'Customizable product', 'unit': self.unit.pk,
            'currency': 'BDT', 'attributes': {'legacy': 'keep'},
            **changes,
        }

    def test_configured_required_choice_appears_on_form_and_is_validated(self):
        add = reverse('common_pages:add-custom-field')
        rejected = self.client.post(add, self.definition(options_input=''))
        self.assertContains(rejected, 'Enter at least one choice.')
        self.assertRedirects(self.client.post(add, self.definition()), reverse('common_pages:custom-fields'))

        product_form = self.client.get(reverse('inventory_pages:add-product'))
        self.assertContains(product_form, 'data-product-custom-field="finish"')
        missing = self.client.post(self.products, self.product_payload(), format='json')
        self.assertEqual(missing.data['errors']['custom_values.finish'], ['This field is required.'])
        invalid = self.client.post(self.products, self.product_payload(custom_values={'finish': 'wrong'}), format='json')
        self.assertEqual(invalid.data['errors']['custom_values.finish'], ['Choose from the available options.'])

        created = self.client.post(self.products, self.product_payload(custom_values={'finish': 'matte'}), format='json')
        self.assertEqual(created.status_code, 201, created.data)
        product = Product.objects.get(sku='CUSTOM-001')
        detail = self.client.get(reverse('inventory:product-detail', args=[product.pk])).data
        self.assertEqual(detail['attributes'], {'legacy': 'keep'})
        self.assertEqual(detail['custom_values'], {'finish': 'matte'})
        self.assertEqual(detail['custom_field_details'], [{'label': 'Finish', 'value': 'Matte'}])

    def test_disabling_a_field_preserves_saved_values_and_choice_keys(self):
        self.client.post(reverse('common_pages:add-custom-field'), self.definition(default_input='gloss'))
        field = ProductCustomField.objects.get()
        self.assertEqual(self.client.post(self.products, self.product_payload(), format='json').status_code, 201)
        product = Product.objects.get(sku='CUSTOM-001')
        edit_field = reverse('common_pages:edit-custom-field', args=[field.pk])
        rejected = self.client.post(edit_field, self.definition(options_input='matte | Matte'))
        self.assertContains(rejected, 'Keep existing choice keys')

        disabled = self.definition()
        disabled.pop('is_active')
        self.assertRedirects(self.client.post(edit_field, disabled), reverse('common_pages:custom-fields'))
        edit_product = self.client.get(reverse('inventory_pages:edit-product', args=[product.pk]))
        self.assertNotContains(edit_product, 'data-product-custom-field="finish"')
        detail = self.client.get(reverse('inventory:product-detail', args=[product.pk])).data
        self.assertEqual(detail['custom_values'], {})
        self.assertEqual(ProductCustomFieldValue.objects.get(product=product, field=field).value, 'gloss')

    def test_private_field_values_are_visible_and_writable_only_with_access(self):
        private = ProductCustomField.objects.create(
            key='internal_review', label='Internal review', kind='checkbox', required=True, admin_only=True,
        )
        created = self.client.post(self.products, self.product_payload(custom_values={'internal_review': False}),
                                   format='json')
        self.assertEqual(created.status_code, 201, created.data)
        product = Product.objects.get(sku='CUSTOM-001')
        detail = reverse('inventory:product-detail', args=[product.pk])
        self.assertEqual(self.client.get(detail).data['custom_values'], {'internal_review': False})

        self.client.force_login(self.editor)
        self.assertNotContains(self.client.get(reverse('inventory_pages:edit-product', args=[product.pk])),
                               'Internal review')
        self.assertEqual(self.client.get(detail).data['custom_values'], {})
        updated = self.client.patch(detail, {'custom_values': {'internal_review': True}}, format='json')
        self.assertEqual(updated.status_code, 400, updated.data)
        updated = self.client.patch(detail, {'name': 'Public edit'}, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertIs(ProductCustomFieldValue.objects.get(product=product, field=private).value, False)
