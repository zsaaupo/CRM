from common.models import ProductStatus
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from common.serializers import AUDIT_FIELDS, CatalogSerializer, ImmutableCodeMixin
from common.services.reorder import parse_product_reorder_levels, save_product_reorder_levels
from people.models import Party
from .services.barcodes import CUSTOM_DIMENSIONS, LABEL_FIELDS, MAX_LABELS, PRESETS, custom_layout
from .services.combos import replace_components, validate_components
from .services.custom_fields import display_value, normalize_value, save_values, visible_definitions
from .services.variants import (
    MANAGED_CHILD_FIELDS, VariantConflict, claim_product_edit, family_details, save_variant_rows,
    validate_conversion, validate_options, validate_overrides,
)
from .models import RAW_MATERIAL_TYPE, Brand, Currency, Product, ProductCategory, ProductType, UnitOfMeasure
from .product_descriptions import clean_description_html, plain_description, render_description


class ProductCategorySerializer(CatalogSerializer):
    class Meta:
        model = ProductCategory
        fields = ['id', 'name', 'code', 'description', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class BrandSerializer(CatalogSerializer):
    class Meta:
        model = Brand
        fields = ['id', 'name', 'website', 'description', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class UnitOfMeasureSerializer(CatalogSerializer):
    base_unit_name = serializers.CharField(source='base_unit.name', read_only=True, default=None)

    class Meta:
        model = UnitOfMeasure
        fields = ['id', 'name', 'code', 'base_unit', 'base_unit_name', 'conversion_factor', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class ProductLookupSerializer(ImmutableCodeMixin, CatalogSerializer):
    pass


class ProductTypeSerializer(ProductLookupSerializer):
    class Meta:
        model = ProductType
        fields = ['id', 'code', 'name', 'description', 'is_active', 'uses_components', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'uses_components']


class StatusSerializer(ProductLookupSerializer):
    class Meta:
        model = ProductStatus
        fields = ['id', 'code', 'name', 'description', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class CurrencySerializer(ProductLookupSerializer):
    base_currency = serializers.SerializerMethodField()
    exchange_rate = serializers.DecimalField(max_digits=20, decimal_places=8,
                                             min_value=Decimal('0.00000001'))

    def get_base_currency(self, obj):
        return settings.INVENTORY_BASE_CURRENCY

    class Meta:
        model = Currency
        fields = ['id', 'code', 'name', 'symbol', 'exchange_rate', 'base_currency', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class ComponentInput(serializers.Serializer):
    product = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6, min_value=Decimal('0.000001'))


class ProductSerializer(CatalogSerializer):
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    product_type = serializers.SlugRelatedField(slug_field='code', queryset=ProductType.objects.all(), required=False)
    status = serializers.SlugRelatedField(slug_field='code', queryset=ProductStatus.objects.all(), required=False)
    image = serializers.ImageField(required=False, allow_null=True)
    display_image = serializers.ImageField(read_only=True)
    supplier = serializers.PrimaryKeyRelatedField(queryset=Party.all_objects.all(), required=False, allow_null=True)
    custom_values = serializers.JSONField(write_only=True, required=False)
    description_html = serializers.CharField(required=False, allow_blank=True, allow_null=True, trim_whitespace=False)
    combo_components = serializers.JSONField(write_only=True, required=False)
    has_variants = serializers.BooleanField(required=False)
    variant_options = serializers.JSONField(write_only=True, required=False)
    variant_overrides = serializers.JSONField(write_only=True, required=False)
    variant_version = serializers.IntegerField(min_value=0, required=False)
    variant_managed = serializers.SerializerMethodField()

    def get_variant_managed(self, product):
        return bool(product.variant_key)

    def validate_variant_matrix(self, attrs):
        raw_options = attrs.pop('variant_options', serializers.empty)
        raw_overrides = attrs.pop('variant_overrides', serializers.empty)
        version = attrs.pop('variant_version', None)
        instance = self.instance
        matrix_enabled = attrs.get('has_variants', bool(instance and instance.has_variants))
        if instance and instance.variant_key:
            changed = [field for field in MANAGED_CHILD_FIELDS if field in attrs and attrs[field] != getattr(instance, field)]
            if changed:
                raise serializers.ValidationError({field: 'Edit this field on the base product’s variant matrix.' for field in changed})
        if instance and instance.has_variants:
            if not matrix_enabled:
                raise serializers.ValidationError({'has_variants': 'A saved variant matrix requires a separate product conversion.'})
            if version != instance.variant_version:
                raise VariantConflict()
        elif version is not None:
            raise VariantConflict()
        if not matrix_enabled:
            if raw_options is not serializers.empty or raw_overrides is not serializers.empty:
                raise serializers.ValidationError({'has_variants': 'Enable variants before supplying options or overrides.'})
            return

        product_type = attrs.get('product_type', instance.product_type if instance else None)
        in_house = attrs.get('is_in_house_production', bool(instance and instance.is_in_house_production))
        base_product = attrs.get('variant_of', instance.variant_of if instance else None)
        if (product_type and (product_type.code != 'goods' or product_type.uses_components)) or in_house or base_product:
            raise serializers.ValidationError({'has_variants': 'Use a standalone purchased Physical goods product for the variant matrix.'})
        if raw_options is serializers.empty:
            raw_options = instance.variant_options if instance else []
        options = validate_options(raw_options)
        overrides = validate_overrides([] if raw_overrides is serializers.empty else raw_overrides, options)
        return options, overrides

    def validate_product_type(self, value):
        if value.code == RAW_MATERIAL_TYPE:
            raise serializers.ValidationError('Use the Raw Material catalog to create raw materials.')
        return value

    def validate(self, attrs):
        matrix = self.validate_variant_matrix(attrs)
        raw_components = attrs.pop('combo_components', serializers.empty)
        submitted = attrs.pop('custom_values', {})
        if not isinstance(submitted, dict):
            raise serializers.ValidationError({'custom_values': 'Send custom fields as a JSON object.'})
        html = attrs.get('description_html')
        if html is not None:
            html = clean_description_html(html)
            attrs['description_html'] = html
            attrs['description'] = plain_description(html)
        elif (self.instance and self.instance.description_html is not None and 'description' in attrs
              and attrs['description'] != self.instance.description):
            attrs['description_html'] = None
        attrs = super().validate(attrs)
        product_type = attrs.get('product_type') or (self.instance.product_type if self.instance else None)
        is_combo = bool(product_type and product_type.uses_components)
        if is_combo:
            currency_id = attrs['currency'].code if 'currency' in attrs else self.instance.currency_id
            if currency_id != settings.INVENTORY_BASE_CURRENCY:
                raise serializers.ValidationError({'currency': 'Use the base currency for a POS combo.'})
            if raw_components is serializers.empty:
                if not self.instance or not self.instance.components.exists():
                    raise serializers.ValidationError({'combo_components': 'Add at least one component.'})
            else:
                components = ComponentInput(data=raw_components, many=True, max_length=100)
                if not components.is_valid():
                    raise serializers.ValidationError({'combo_components': components.errors})
                validate_components(components.validated_data, self.instance)
                attrs['combo_components'] = components.validated_data
        elif raw_components is not serializers.empty and raw_components:
            raise serializers.ValidationError({'combo_components': 'Choose a component-stock product type first.'})
        user = getattr(self.context.get('request'), 'user', None)
        fields = {field.key: field for field in visible_definitions(user)}
        errors = {key: 'Unknown or unavailable custom field.' for key in submitted.keys() - fields.keys()}
        existing = (
            set(self.instance.custom_field_values.values_list('field_id', flat=True)) if self.instance and fields else set()
        )
        values = {}
        for key, field in fields.items():
            if key in submitted:
                try:
                    value = normalize_value(field.kind, field.options, submitted[key])
                except DjangoValidationError as exc:
                    errors[key] = exc.messages
                    continue
                values[field.pk] = value
            elif self.instance is None and field.default_value is not None:
                value = values[field.pk] = field.default_value
            elif field.pk in existing:
                continue
            else:
                value = None
            if field.required and value is None:
                errors[key] = 'This field is required.'
        if errors:
            raise serializers.ValidationError({'custom_values': errors})
        if values:
            attrs['custom_values'] = values
        if matrix is not None:
            attrs['_variant_matrix'] = matrix
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.has_variants:
            data.pop('variant_version', None)
        elif not isinstance(self.parent, serializers.ListSerializer):
            user = getattr(self.context.get('request'), 'user', None)
            data.update(family_details(instance, user))
        return data

    def create(self, validated_data):
        matrix = validated_data.pop('_variant_matrix', None)
        if matrix is not None:
            validated_data.update(variant_options=matrix[0], variant_version=1)
        values = validated_data.pop('custom_values', {})
        components = validated_data.pop('combo_components', None)
        product = super().create(validated_data)
        if components is not None:
            replace_components(product, components)
        save_values(product, values)
        if matrix is not None:
            save_variant_rows(product, *matrix, product.modified_by, self.context['request'].user)
        return product

    def update(self, instance, validated_data):
        matrix = validated_data.pop('_variant_matrix', None)
        instance = claim_product_edit(instance, instance.variant_version)
        if matrix is not None:
            if not instance.has_variants:
                validate_conversion(instance)
            elif 'unit' in validated_data and instance.unit_id != validated_data['unit'].pk:
                raise serializers.ValidationError({'unit': 'Create a new product family to change the stock unit.'})
            validated_data.update(variant_options=matrix[0], variant_version=instance.variant_version + 1)
        values = validated_data.pop('custom_values', {})
        components = validated_data.pop('combo_components', None)
        product = super().update(instance, validated_data)
        if components is not None:
            replace_components(product, components)
        save_values(product, values)
        if matrix is not None:
            save_variant_rows(product, *matrix, product.modified_by, self.context['request'].user)
        return product

    class Meta:
        model = Product
        fields = [
            'id', 'public_id', 'sku', 'name', 'barcode', 'product_type', 'status',
            'category', 'brand', 'unit', 'supplier', 'variant_of', 'description', 'description_html', 'image', 'display_image',
            'manufacturer', 'manufacturer_part_number', 'attributes', 'custom_values', 'currency', 'combo_components',
            'cost_price', 'sale_price', 'promo_price', 'promo_start_date', 'promo_end_date',
            'minimum_sale_price', 'Whole_sale_price',
            'has_variants', 'variant_options', 'variant_overrides', 'variant_version', 'variant_managed', 'variant_retired',
            'product_tax', 'is_returnable', 'is_featured', 'is_in_house_production', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'public_id']


class ProductCreateSerializer(ProductSerializer):
    reorder_levels = serializers.JSONField(write_only=True, required=False, allow_null=True)

    class Meta(ProductSerializer.Meta):
        fields = [*ProductSerializer.Meta.fields, 'reorder_levels']

    def validate(self, attrs):
        raw_levels = attrs.pop('reorder_levels', serializers.empty)
        attrs = super().validate(attrs)
        if raw_levels is not serializers.empty:
            if raw_levels and attrs.get('has_variants'):
                raise serializers.ValidationError({'reorder_levels': 'Set reorder levels on the individual variants.'})
            if raw_levels and attrs.get('product_type') and attrs['product_type'].uses_components:
                raise serializers.ValidationError({'reorder_levels': 'Set reorder levels on the combo components.'})
            attrs['reorder_levels'] = parse_product_reorder_levels(raw_levels, self.context['request'].user)
        return attrs

    def create(self, validated_data):
        levels = validated_data.pop('reorder_levels', [])
        product = super().create(validated_data)
        save_product_reorder_levels(product, levels, self.context['request'].user)
        return product


class ProductDetailSerializer(ProductSerializer):
    product_type_name = serializers.CharField(source='product_type.name', read_only=True)
    status_name = serializers.CharField(source='status.name', read_only=True)
    category_name = serializers.CharField(source='category.name', read_only=True, default=None)
    brand_name = serializers.CharField(source='brand.name', read_only=True, default=None)
    unit_name = serializers.CharField(source='unit.name', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True, default=None)
    currency_name = serializers.CharField(source='currency.name', read_only=True)
    variant_of_name = serializers.CharField(source='variant_of.name', read_only=True, default=None)
    variant_of_sku = serializers.CharField(source='variant_of.sku', read_only=True, default=None)
    base_image = serializers.ImageField(source='variant_of.image', read_only=True, default=None)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['description_html'] = render_description(instance.description, instance.description_html)
        if instance.product_type.uses_components:
            data['combo_components'] = [
                {'product': row.product_id, 'name': row.product.name, 'sku': row.product.sku,
                 'unit': row.unit.code, 'quantity': str(row.quantity), 'cost': str(row.product.cost_price)}
                for row in instance.components.select_related('product', 'unit')
            ]
        user = getattr(self.context.get('request'), 'user', None)
        if user is None:
            return data
        entries = instance.custom_field_values.filter(field__in=visible_definitions(user)).select_related('field')
        entries = list(entries.order_by('field_id'))
        data['custom_values'] = {entry.field.key: entry.value for entry in entries}
        data['custom_field_details'] = [
            {'label': entry.field.label, 'value': display_value(entry.field, entry.value)} for entry in entries
        ]
        return data

    class Meta(ProductSerializer.Meta):
        fields = [*ProductSerializer.Meta.fields, 'product_type_name', 'status_name', 'category_name',
                  'brand_name', 'unit_name', 'unit_code', 'supplier_name', 'currency_name', 'variant_of_name', 'variant_of_sku',
                  'base_image']


# ==============================================================================
# Barcode Printing (merged from barcode_views.py)
# ==============================================================================

class BarcodeLineSerializer(serializers.Serializer):
    product_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.IntegerField(min_value=1, max_value=MAX_LABELS)


class LabelConfigSerializer(serializers.Serializer):
    auto_retail_barcodes = serializers.BooleanField(default=False)

    def get_fields(self):
        fields = super().get_fields()
        for key, _ in LABEL_FIELDS:
            fields[f'show_{key}'] = serializers.BooleanField(default=True)
            fields[f'{key}_size'] = serializers.IntegerField(min_value=6, max_value=36, default=15)
        return fields


class CustomPaperSerializer(serializers.Serializer):
    def get_fields(self):
        return {
            key: serializers.DecimalField(
                max_digits=7, decimal_places=3, max_value=Decimal('1000'),
                min_value=Decimal('0.001') if key.endswith(('width', 'height')) else Decimal(0),
            )
            for key, _, _ in CUSTOM_DIMENSIONS
        }


class PaperConfigSerializer(serializers.Serializer):
    preset = serializers.ChoiceField(choices=[*PRESETS, 'custom'])
    custom = CustomPaperSerializer(required=False, allow_null=True)

    def validate(self, attrs):
        dimensions = attrs.get('custom')
        if attrs['preset'] == 'custom':
            if dimensions is None:
                raise serializers.ValidationError({'custom': 'Enter the custom paper dimensions.'})
            try:
                attrs['layout'] = custom_layout(dimensions)
            except ValueError as exc:
                raise serializers.ValidationError({'custom': str(exc)}) from exc
        else:
            if dimensions is not None:
                raise serializers.ValidationError({'custom': 'Select Custom paper to use these dimensions.'})
            attrs['layout'] = PRESETS[attrs['preset']][1]
        return attrs


class PrintBarcodesSerializer(serializers.Serializer):
    items = BarcodeLineSerializer(many=True, allow_empty=False, max_length=MAX_LABELS)
    label_config = LabelConfigSerializer()
    paper_config = PaperConfigSerializer()

    def validate_items(self, items):
        if sum(item['quantity'] for item in items) > MAX_LABELS:
            raise serializers.ValidationError(f'Print up to {MAX_LABELS} labels per batch.')
        if len({item['product_id'] for item in items}) != len(items):
            raise serializers.ValidationError('Use one queue row per product.')
        return items
