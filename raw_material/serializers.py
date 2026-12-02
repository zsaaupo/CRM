from copy import copy
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from common.serializers import AUDIT_FIELDS, CatalogSerializer
from inventory.models import RAW_MATERIAL_TYPE, Product, ProductType
from inventory.serializers import ProductSerializer
from warehouse.scope import WarehouseScopedSerializerMixin

from .models import BillOfMaterials, BOMComponent, ProductionMaterialLine, ProductionOrder, RawMaterial
from .services import (
    ProductionBusy, calculate_bom_requirements, lock_production_order, lock_raw_material,
    production_material_availability, require_bom_component_permission, require_production_line_permission,
)


class RawMaterialProductSerializer(ProductSerializer):
    product_type = serializers.CharField(source='product_type_id', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)

    class Meta(ProductSerializer.Meta):
        fields = ['public_id', 'sku', 'name', 'product_type', 'status', 'unit', 'unit_code', 'currency',
                  'category', 'supplier', 'cost_price', 'description', 'attributes', 'barcode']


class RawMaterialSerializer(WarehouseScopedSerializerMixin, serializers.ModelSerializer):
    id = serializers.IntegerField(source='pk', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6, read_only=True)
    low_stock = serializers.BooleanField(read_only=True)

    class Meta:
        model = RawMaterial
        fields = ['id', 'warehouse', 'warehouse_name', 'reorder_level', 'quantity', 'low_stock', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS
        extra_kwargs = {'warehouse': {'required': False}}

    def get_fields(self):
        fields = super().get_fields()
        # Keep product fields flat in the API and reuse their catalog validation.
        for name, field in RawMaterialProductSerializer().get_fields().items():
            field.source = f'product.{field.source or name}'
            fields[name] = field
        return fields

    def validate(self, attrs):
        attrs = super().validate(attrs)
        material = copy(self.instance) if self.instance else RawMaterial()
        if 'warehouse' in attrs:
            material.warehouse = attrs['warehouse']
        try:
            material.clean()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc

        product_data = dict(attrs.get('product', {}))
        if self.instance is None:
            product_data['product_type'] = ProductType.objects.get(code=RAW_MATERIAL_TYPE)
        attrs['product'] = ProductSerializer(self.instance.product if self.instance else None).validate(product_data)
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        product_data = validated_data.pop('product')
        product = ProductSerializer().create({**product_data, 'create_by': validated_data.get('create_by'),
                                              'modified_by': validated_data.get('modified_by')})
        return super().create({**validated_data, 'product': product})

    @transaction.atomic
    def update(self, instance, validated_data):
        self.instance = lock_raw_material(instance.pk, self.context['request'].user)
        validated_data = self.validate(validated_data)
        product_data = validated_data.pop('product')
        ProductSerializer().update(self.instance.product, {**product_data, 'modified_by': validated_data.get('modified_by')})
        return super().update(self.instance, validated_data)


class RawMaterialDetailSerializer(RawMaterialSerializer):
    status_name = serializers.CharField(source='product.status.name', read_only=True)
    category_name = serializers.CharField(source='product.category.name', read_only=True, default=None)
    supplier_name = serializers.CharField(source='product.supplier.name', read_only=True, default=None)
    unit_name = serializers.CharField(source='product.unit.name', read_only=True)

    class Meta(RawMaterialSerializer.Meta):
        fields = [*RawMaterialSerializer.Meta.fields, 'status_name', 'category_name', 'supplier_name', 'unit_name']


class BOMComponentSerializer(CatalogSerializer):
    raw_material_name = serializers.CharField(source='raw_material.name', read_only=True)
    raw_material_sku = serializers.CharField(source='raw_material.sku', read_only=True)
    unit_name = serializers.CharField(source='unit.name', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)
    stock_unit_code = serializers.CharField(source='raw_material.unit.code', read_only=True)

    class Meta:
        model = BOMComponent
        fields = [
            'id', 'bom', 'line_number', 'raw_material', 'raw_material_name', 'raw_material_sku',
            'unit', 'unit_name', 'unit_code', 'stock_unit_code', 'qty_per_base_output',
            'wastage_percent', 'quantity_basis', 'issue_multiple', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = AUDIT_FIELDS


class NestedLineSerializer(serializers.ModelSerializer):
    """Validate an unsaved child line before its parent header exists."""

    parent_field = ''
    id = serializers.IntegerField(required=False, min_value=1)

    def validate(self, attrs):
        candidate = self.Meta.model(**{name: value for name, value in attrs.items() if name != 'id'})
        try:
            candidate.full_clean(exclude=[self.parent_field, *AUDIT_FIELDS])
        except DjangoValidationError as exc:
            errors = exc.message_dict if hasattr(exc, 'message_dict') else {'__all__': exc.messages}
            raise serializers.ValidationError({
                'non_field_errors' if name == '__all__' else name: messages
                for name, messages in errors.items()
            }) from exc
        return attrs


class BOMLineSerializer(NestedLineSerializer):
    parent_field = 'bom'
    raw_material = serializers.PrimaryKeyRelatedField(
        queryset=Product.objects.filter(product_type_id=RAW_MATERIAL_TYPE),
    )

    class Meta:
        model = BOMComponent
        fields = [
            'id', 'line_number', 'raw_material', 'unit',
            'qty_per_base_output', 'wastage_percent', 'quantity_basis', 'issue_multiple',
        ]


def replace_bom_components(bom, components, actor, check_permission):
    existing = {item.pk: item for item in bom.components.all()}
    seen = set()
    kept_ids = []
    for item in components:
        item_id = item.get('id')
        if item_id is not None:
            if item_id not in existing or item_id in seen:
                raise serializers.ValidationError({'components': 'Invalid BOM component reference.'})
            seen.add(item_id)
            check_permission('change')
            record = existing[item_id]
            for field, value in item.items():
                if field != 'id':
                    setattr(record, field, value)
            record.bom = bom
            record.modified_by = actor
            record.full_clean()
            record.save()
            kept_ids.append(record.pk)
        else:
            check_permission('add')
            record = BOMComponent(bom=bom, create_by=actor, modified_by=actor, **{
                k: v for k, v in item.items() if k != 'id'
            })
            record.full_clean()
            record.save()
            kept_ids.append(record.pk)
    removed = bom.components.exclude(pk__in=kept_ids)
    if removed.exists():
        check_permission('delete')
        removed.delete()


class BillOfMaterialsSerializer(CatalogSerializer):
    finished_product_name = serializers.CharField(source='finished_product.name', read_only=True)
    finished_product_sku = serializers.CharField(source='finished_product.sku', read_only=True)
    finished_product_unit = serializers.CharField(source='finished_product.unit.code', read_only=True)
    bom_code = serializers.CharField(max_length=50, required=False)

    class Meta:
        model = BillOfMaterials
        fields = [
            'id', 'bom_code', 'name', 'finished_product', 'finished_product_name',
            'finished_product_sku', 'finished_product_unit', 'base_output_qty', 'is_active',
            'notes', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = AUDIT_FIELDS


class BillOfMaterialsCreateSerializer(BillOfMaterialsSerializer):
    components = BOMLineSerializer(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(BillOfMaterialsSerializer.Meta):
        fields = [*BillOfMaterialsSerializer.Meta.fields, 'components']

    def validate_components(self, components):
        lines = set()
        materials = set()
        errors = []
        for item in components:
            if self.instance is None and 'id' in item:
                raise serializers.ValidationError('New BOM components must not include existing IDs.')
            row_errors = {}
            if item['line_number'] in lines:
                row_errors['line_number'] = ['Line numbers must be unique within this BOM.']
            if item['raw_material'].pk in materials:
                row_errors['raw_material'] = ['Each raw material can appear only once per BOM.']
            lines.add(item['line_number'])
            materials.add(item['raw_material'].pk)
            errors.append(row_errors)
        if any(errors):
            raise serializers.ValidationError(errors)
        return components

    def validate(self, attrs):
        components = attrs.pop('components', None)
        attrs = super().validate(attrs)
        if self.instance is None and not components:
            raise serializers.ValidationError({'components': 'Add at least one raw material component.'})
        if components is not None:
            attrs['components'] = components
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        components = validated_data.pop('components', [])
        bom = super().create(validated_data)
        for item in components:
            record = BOMComponent(
                bom=bom, create_by=bom.create_by, modified_by=bom.modified_by,
                **{k: v for k, v in item.items() if k != 'id'},
            )
            record.full_clean()
            record.save()
        return bom

    @transaction.atomic
    def update(self, instance, validated_data):
        components = validated_data.pop('components', None)
        bom = super().update(instance, validated_data)
        if components is not None:
            request = self.context.get('request')
            replace_bom_components(
                bom, components, bom.modified_by,
                lambda action: require_bom_component_permission(request, action),
            )
        return bom


class BillOfMaterialsDetailSerializer(BillOfMaterialsSerializer):
    components = BOMComponentSerializer(many=True, read_only=True)
    requirements_preview = serializers.SerializerMethodField()

    def get_requirements_preview(self, obj):
        return calculate_bom_requirements(obj, obj.base_output_qty)['requirements']

    class Meta(BillOfMaterialsSerializer.Meta):
        fields = [*BillOfMaterialsSerializer.Meta.fields, 'components', 'requirements_preview']


class BOMPreviewSerializer(serializers.Serializer):
    bom = serializers.PrimaryKeyRelatedField(queryset=BillOfMaterials.objects.all())
    output_qty = serializers.DecimalField(max_digits=18, decimal_places=6, min_value=Decimal('0.000001'))
    warehouse = serializers.IntegerField(required=False, allow_null=True)


class ProductionMaterialLineSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_parent_field = 'production_order'
    raw_material_name = serializers.CharField(source='raw_material.name', read_only=True)
    raw_material_sku = serializers.CharField(source='raw_material.sku', read_only=True)
    unit_name = serializers.CharField(source='unit.name', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)
    stock_unit_code = serializers.CharField(source='raw_material.unit.code', read_only=True)

    @transaction.atomic
    def create(self, validated_data):
        lock_production_order(validated_data['production_order'].pk, self.context['request'].user)
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        destination = validated_data.get('production_order')
        for pk in sorted({instance.production_order_id, destination.pk if destination else instance.production_order_id}):
            lock_production_order(pk, self.context['request'].user)
        current = ProductionMaterialLine.objects.filter(pk=instance.pk).first()
        if current is None:
            raise NotFound('Production material line not found.')
        if current.production_order_id != instance.production_order_id:
            raise ProductionBusy()
        self.instance = current
        return super().update(current, self.validate(validated_data))

    class Meta:
        model = ProductionMaterialLine
        fields = [
            'id', 'production_order', 'line_number', 'raw_material', 'raw_material_name',
            'raw_material_sku', 'unit', 'unit_name', 'unit_code', 'stock_unit_code',
            'planned_qty', 'actual_qty', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = AUDIT_FIELDS


class ProductionOrderSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    bom_code = serializers.CharField(source='bom.bom_code', read_only=True)
    bom_name = serializers.CharField(source='bom.name', read_only=True)
    finished_product_name = serializers.CharField(source='finished_product.name', read_only=True)
    finished_product_sku = serializers.CharField(source='finished_product.sku', read_only=True)
    finished_product_unit = serializers.CharField(source='finished_product.unit.code', read_only=True)

    class Meta:
        model = ProductionOrder
        fields = [
            'id', 'order_number', 'warehouse', 'warehouse_name', 'bom', 'bom_code', 'bom_name',
            'finished_product', 'finished_product_name', 'finished_product_sku', 'finished_product_unit',
            'planned_qty', 'actual_good_qty', 'order_date', 'notes', 'is_completed', 'completed_at',
            *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'order_number', 'actual_good_qty', 'is_completed', 'completed_at']
        extra_kwargs = {'finished_product': {'required': False}}

    def validate(self, attrs):
        bom = attrs.get('bom') or getattr(self.instance, 'bom', None)
        if bom and 'finished_product' not in attrs:
            attrs['finished_product'] = bom.finished_product
        return super().validate(attrs)

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = lock_production_order(instance.pk, self.context['request'].user)
        self.instance = instance
        return super().update(instance, self.validate(validated_data))


class ProductionOrderLineInputSerializer(NestedLineSerializer):
    parent_field = 'production_order'
    raw_material = serializers.PrimaryKeyRelatedField(
        queryset=Product.objects.filter(product_type_id=RAW_MATERIAL_TYPE),
    )

    class Meta:
        model = ProductionMaterialLine
        fields = ['id', 'line_number', 'raw_material', 'unit', 'planned_qty']


def replace_production_lines(order, items, actor, check_permission):
    existing = {item.pk: item for item in order.items.all()}
    seen = set()
    kept_ids = []
    for item in items:
        item_id = item.get('id')
        if item_id is not None:
            if item_id not in existing or item_id in seen:
                raise serializers.ValidationError({'items': 'Invalid production material line reference.'})
            seen.add(item_id)
            check_permission('change')
            record = existing[item_id]
            for field, value in item.items():
                if field != 'id':
                    setattr(record, field, value)
            record.production_order = order
            record.modified_by = actor
            record.full_clean()
            record.save()
            kept_ids.append(record.pk)
        else:
            check_permission('add')
            record = ProductionMaterialLine(production_order=order, create_by=actor, modified_by=actor, **{
                k: v for k, v in item.items() if k != 'id'
            })
            record.full_clean()
            record.save()
            kept_ids.append(record.pk)
    removed = order.items.exclude(pk__in=kept_ids)
    if removed.exists():
        check_permission('delete')
        removed.delete()


def build_lines_from_bom(bom, planned_qty):
    calc = calculate_bom_requirements(bom, planned_qty)
    if not calc['requirements']:
        raise serializers.ValidationError({'bom': 'The selected BOM has no raw material components.'})
    return [
        {
            'line_number': row['line_number'],
            'raw_material_id': row['raw_material'],
            'unit_id': row['unit'],
            'planned_qty': Decimal(row['planned_qty']),
        }
        for row in calc['requirements']
    ]


class ProductionOrderCreateSerializer(ProductionOrderSerializer):
    items = ProductionOrderLineInputSerializer(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(ProductionOrderSerializer.Meta):
        fields = [*ProductionOrderSerializer.Meta.fields, 'items']

    def validate_items(self, items):
        lines = set()
        materials = set()
        errors = []
        for item in items:
            if self.instance is None and 'id' in item:
                raise serializers.ValidationError('New production lines must not include existing IDs.')
            row_errors = {}
            if item['line_number'] in lines:
                row_errors['line_number'] = ['Line numbers must be unique within this production order.']
            if item['raw_material'].pk in materials:
                row_errors['raw_material'] = ['Each raw material can appear only once per production order.']
            lines.add(item['line_number'])
            materials.add(item['raw_material'].pk)
            errors.append(row_errors)
        if any(errors):
            raise serializers.ValidationError(errors)
        return items

    def validate(self, attrs):
        items = attrs.pop('items', None)
        attrs = super().validate(attrs)
        if items is not None:
            attrs['items'] = items
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        items = validated_data.pop('items', None)
        order = super().create(validated_data)
        if items is None:
            for row in build_lines_from_bom(order.bom, order.planned_qty):
                line = ProductionMaterialLine(
                    production_order=order, create_by=order.create_by, modified_by=order.modified_by, **row,
                )
                line.full_clean()
                line.save()
        else:
            for item in items:
                line = ProductionMaterialLine(
                    production_order=order, create_by=order.create_by, modified_by=order.modified_by,
                    **{k: v for k, v in item.items() if k != 'id'},
                )
                line.full_clean()
                line.save()
        return order

    @transaction.atomic
    def update(self, instance, validated_data):
        items = validated_data.pop('items', None)
        order = super().update(instance, validated_data)
        request = self.context.get('request')
        if items is not None:
            replace_production_lines(
                order, items, order.modified_by,
                lambda action: require_production_line_permission(request, action),
            )
        elif 'bom' in validated_data or 'planned_qty' in validated_data:
            order.items.all().delete()
            for row in build_lines_from_bom(order.bom, order.planned_qty):
                line = ProductionMaterialLine(
                    production_order=order, create_by=order.modified_by, modified_by=order.modified_by, **row,
                )
                line.full_clean()
                line.save()
        return order


class ProductionOrderDetailSerializer(ProductionOrderSerializer):
    material_availability = serializers.SerializerMethodField()

    def get_material_availability(self, obj):
        return production_material_availability(obj)

    class Meta(ProductionOrderSerializer.Meta):
        fields = [*ProductionOrderSerializer.Meta.fields, 'material_availability']


class ProductionMaterialConfirmSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    raw_material = serializers.IntegerField(required=False)
    actual_qty = serializers.DecimalField(max_digits=18, decimal_places=6, min_value=Decimal('0'))

    def validate(self, attrs):
        if attrs.get('id') is None and attrs.get('raw_material') is None:
            raise serializers.ValidationError('Provide line id or raw_material.')
        return attrs


class ProductionCompleteSerializer(serializers.Serializer):
    production_order_id = serializers.IntegerField(min_value=1)
    is_completed = serializers.BooleanField(default=True)
    actual_good_qty = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal('0.000001'), required=False,
    )
    materials = ProductionMaterialConfirmSerializer(many=True, required=False)

    def validate_is_completed(self, value):
        if value is not True:
            raise serializers.ValidationError('Confirm completion with is_completed=true.')
        return value


class ProductionLineFilterSerializer(serializers.Serializer):
    production_order = serializers.IntegerField(required=False, min_value=1)


class BOMComponentFilterSerializer(serializers.Serializer):
    bom = serializers.IntegerField(required=False, min_value=1)
