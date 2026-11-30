from common.models import ProductStatus
from decimal import Decimal

from django.conf import settings
from rest_framework import serializers

from common.serializers import AUDIT_FIELDS, CatalogSerializer
from common.services.reorder import parse_product_reorder_levels, save_product_reorder_levels
from people.models import Party
from .models import RAW_MATERIAL_TYPE, Brand, Currency, Product, ProductCategory, ProductType, UnitOfMeasure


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


class ProductLookupSerializer(CatalogSerializer):
    def validate_code(self, value):
        if self.instance and value != self.instance.code:
            raise serializers.ValidationError('The code cannot be changed after creation.')
        return value


class ProductTypeSerializer(ProductLookupSerializer):
    class Meta:
        model = ProductType
        fields = ['id', 'code', 'name', 'description', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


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


class ProductSerializer(CatalogSerializer):
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    product_type = serializers.SlugRelatedField(slug_field='code', queryset=ProductType.objects.all(), required=False)
    status = serializers.SlugRelatedField(slug_field='code', queryset=ProductStatus.objects.all(), required=False)
    image = serializers.ImageField(required=False, allow_null=True)
    supplier = serializers.PrimaryKeyRelatedField(queryset=Party.all_objects.all(), required=False, allow_null=True)

    def validate_product_type(self, value):
        if value.code == RAW_MATERIAL_TYPE:
            raise serializers.ValidationError('Use the Raw Material catalog to create raw materials.')
        return value

    class Meta:
        model = Product
        fields = [
            'id', 'public_id', 'sku', 'name', 'barcode', 'product_type', 'status',
            'category', 'brand', 'unit', 'supplier', 'variant_of', 'description', 'image',
            'manufacturer', 'manufacturer_part_number', 'attributes', 'currency',
            'cost_price', 'sale_price', 'promo_price', 'promo_start_date', 'promo_end_date',
            'minimum_sale_price', 'Whole_sale_price',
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

    class Meta(ProductSerializer.Meta):
        fields = [*ProductSerializer.Meta.fields, 'product_type_name', 'status_name', 'category_name',
                  'brand_name', 'unit_name', 'unit_code', 'supplier_name', 'currency_name', 'variant_of_name', 'variant_of_sku']
