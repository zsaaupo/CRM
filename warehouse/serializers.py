from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.utils.functional import cached_property
from rest_framework import serializers

from account.permissions import has_role_permissions
from common.serializers import AUDIT_FIELDS, CatalogSerializer

from .models import (
    RoleWarehouseAccess, Stock, StockAdjustment, StockAdjustmentItem, StockCount, WareHouse, WarehouseTransfer,
    WarehouseTransferItem,
)
from .scope import WarehouseScopedSerializerMixin, warehouse_scope
from .services import (
    CountEntry, TransferCompleted, check_assignment_scope, check_transfer_warehouses, create_warehouse_transfer,
    lock_assignment_write, lock_editable_adjustment, parse_count_file, parse_transfer_csv_items,
    save_adjustment_items, saved_adjustment_record, update_warehouse_transfer,
)


# Warehouses & stock


class WareHouseSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    """Apply shared model validation and read-only audit fields."""
    warehouse_is_record = True

    class Meta:
        model = WareHouse
        fields = ['id', 'name', 'address', 'phone', 'email', 'code', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class StockReadSerializer(serializers.ModelSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True)
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    unit_name = serializers.CharField(source='product.unit.name', read_only=True)
    unit_code = serializers.CharField(source='product.unit.code', read_only=True)

    class Meta:
        model = Stock
        fields = ['id', 'warehouse', 'warehouse_name', 'warehouse_code', 'product', 'product_name',
                  'product_sku', 'quantity', 'unit_name', 'unit_code', *AUDIT_FIELDS[1:]]
        read_only_fields = fields


class StockFilterSerializer(serializers.Serializer):
    warehouse = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)
    product = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)


class StockChartFilterSerializer(serializers.Serializer):
    warehouse = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)


# Warehouse transfers


class WarehouseTransferLineSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False, min_value=1)
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    unit_name = serializers.CharField(source='unit.name', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)

    class Meta:
        model = WarehouseTransferItem
        fields = ['id', 'line_number', 'product', 'product_name', 'product_sku', 'unit', 'unit_name', 'unit_code', 'quantity']

    def validate(self, attrs):
        candidate = WarehouseTransferItem(**attrs)
        try:
            candidate.full_clean(exclude=['transfer', *AUDIT_FIELDS])
        except DjangoValidationError as exc:
            errors = exc.message_dict if hasattr(exc, 'message_dict') else {'__all__': exc.messages}
            raise serializers.ValidationError({'non_field_errors' if key == '__all__' else key: messages
                                               for key, messages in errors.items()}) from exc
        return attrs


class WarehouseTransferSerializer(CatalogSerializer):
    source_warehouse_name = serializers.CharField(source='source_warehouse.name', read_only=True)
    destination_warehouse_name = serializers.CharField(source='destination_warehouse.name', read_only=True)
    items = WarehouseTransferLineSerializer(many=True, required=False, allow_empty=False)
    item_count = serializers.SerializerMethodField()
    product_summary = serializers.SerializerMethodField()

    class Meta:
        model = WarehouseTransfer
        fields = ['id', 'transfer_number', 'source_warehouse', 'source_warehouse_name',
                  'destination_warehouse', 'destination_warehouse_name', 'transfer_date', 'notes',
                  'is_completed', 'item_count', 'product_summary', 'items', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'transfer_number', 'is_completed']

    def get_item_count(self, record):
        return len(record.items.all())

    def get_product_summary(self, record):
        items = list(record.items.all())
        summary = ', '.join(f'{item.product.sku} — {item.product.name}' for item in items[:3])
        return f'{summary} (+{len(items) - 3} more)' if len(items) > 3 else summary

    def validate_items(self, items):
        numbers = [item['line_number'] for item in items]
        if len(set(numbers)) != len(numbers):
            raise serializers.ValidationError('Line numbers must be unique within the transfer.')
        ids = [item['id'] for item in items if 'id' in item]
        if self.instance is None and ids:
            raise serializers.ValidationError('New transfer items must not include existing IDs.')
        if len(set(ids)) != len(ids):
            raise serializers.ValidationError('Item IDs must be unique within the transfer.')
        return items

    def validate_header(self, attrs):
        if self.instance and self.instance.is_completed:
            raise TransferCompleted()
        scope = warehouse_scope(self.context['request'].user)
        warehouses = {}
        for name in ['source_warehouse', 'destination_warehouse']:
            warehouse = attrs.get(name, getattr(self.instance, name, None))
            warehouses[name] = warehouse
            if warehouse is not None and not warehouse.is_active and (
                self.instance is None or warehouse.pk != getattr(self.instance, f'{name}_id')
            ):
                raise serializers.ValidationError({name: 'Choose an active warehouse.'})
        check_transfer_warehouses(
            scope,
            warehouses['source_warehouse'].pk if warehouses['source_warehouse'] else None,
            warehouses['destination_warehouse'].pk if warehouses['destination_warehouse'] else None,
        )
        return super().validate(attrs)

    def validate(self, attrs):
        for name in ['product', 'quantity', 'unit']:
            if name in self.initial_data:
                raise serializers.ValidationError({name: 'Supply product, unit and quantity inside items.'})
        items = attrs.pop('items', None)
        if self.instance is None and items is None:
            raise serializers.ValidationError({'items': 'Add at least one product.'})
        attrs = self.validate_header(attrs)
        if items is not None:
            attrs['items'] = items
        return attrs

    def loaded_record(self, record):
        return WarehouseTransfer.objects.select_related('source_warehouse', 'destination_warehouse').prefetch_related(
            Prefetch('items', queryset=WarehouseTransferItem.objects.select_related('product', 'unit'))).get(pk=record.pk)

    def create(self, validated_data):
        return create_warehouse_transfer(
            self.context['request'].user,
            validated_data,
            self.validate_items,
            self.validate_header,
            lambda values: super(WarehouseTransferSerializer, self).create(values),
            self.loaded_record,
        )

    def update(self, instance, validated_data):
        def set_instance(current):
            self.instance = current

        return update_warehouse_transfer(
            instance,
            self.context['request'].user,
            validated_data,
            set_instance,
            self.validate_items,
            self.validate_header,
            lambda current, values: super(WarehouseTransferSerializer, self).update(current, values),
            self.loaded_record,
        )


class TransferCSVItemsField(serializers.FileField):
    def to_internal_value(self, data):
        quantity_field = WarehouseTransferLineSerializer().fields['quantity']
        return parse_transfer_csv_items(super().to_internal_value(data), quantity_field)


class WarehouseTransferImportSerializer(WarehouseTransferSerializer):
    items = WarehouseTransferLineSerializer(many=True, read_only=True)
    file = TransferCSVItemsField(source='items', write_only=True)

    class Meta(WarehouseTransferSerializer.Meta):
        fields = [*WarehouseTransferSerializer.Meta.fields, 'file']


class TransferCompleteSerializer(serializers.Serializer):
    transfer_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    is_completed = serializers.BooleanField()

    def validate_is_completed(self, value):
        if not value:
            raise serializers.ValidationError('Set is_completed to true to complete the transfer.')
        return value


# Role warehouse access


class RoleWarehouseAccessSerializer(CatalogSerializer):
    role_name = serializers.CharField(source='role.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True, default=None)

    class Meta:
        model = RoleWarehouseAccess
        fields = ['id', 'role', 'role_name', 'warehouse', 'warehouse_name', 'warehouse_code',
                  'all_warehouses', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS

    def validate_role(self, value):
        if self.instance and value.pk != self.instance.role_id:
            raise serializers.ValidationError('The assigned role cannot be changed. Update its existing assignment instead.')
        return value

    def validate(self, attrs):
        if 'user' in self.initial_data:
            raise serializers.ValidationError({'user': 'Warehouse access belongs to a role. Supply the role field.'})
        return super().validate(attrs)

    def get_actor(self):
        return self.context.get('actor') or self.context['request'].user

    @transaction.atomic
    def create(self, validated_data):
        scope, _ = lock_assignment_write(self.get_actor(), validated_data['role'].pk)
        warehouse = validated_data.get('warehouse')
        check_assignment_scope(scope, warehouse.pk if warehouse else None, validated_data.get('all_warehouses', False))
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        scope, current = lock_assignment_write(self.get_actor(), instance.role_id, instance.pk)
        self.instance = current
        validated_data = self.validate(validated_data)
        warehouse = validated_data.get('warehouse', current.warehouse)
        check_assignment_scope(scope, warehouse.pk if warehouse else None,
                               validated_data.get('all_warehouses', current.all_warehouses))
        return super().update(current, validated_data)


class RoleWarehouseAccessFilterSerializer(serializers.Serializer):
    role = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)
    warehouse = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False)
    all_warehouses = serializers.BooleanField(required=False)


class RoleWarehouseAccessOptionsFilterSerializer(serializers.Serializer):
    role = serializers.IntegerField(min_value=1, max_value=9223372036854775807)


# Stock adjustments


ADJUSTMENT_RECORDS = StockAdjustment.objects.select_related('warehouse').prefetch_related(Prefetch(
    'items', queryset=StockAdjustmentItem.objects.select_related('product', 'unit'),
))


class StockAdjustmentLineSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)

    class Meta:
        model = StockAdjustmentItem
        fields = ['id', 'line_number', 'product', 'product_name', 'product_sku', 'unit', 'unit_code', 'operation', 'quantity']
        read_only_fields = ['line_number', 'unit']

    def validate(self, attrs):
        # Including items in a PATCH replaces the line selection, so each supplied line is complete.
        missing = {'product', 'operation', 'quantity'} - attrs.keys()
        if missing:
            raise serializers.ValidationError({field: 'This field is required.' for field in sorted(missing)})
        return attrs


class StockAdjustmentSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    items = StockAdjustmentLineSerializer(many=True, required=False, allow_empty=False)
    item_count = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()

    class Meta:
        model = StockAdjustment
        fields = ['id', 'adjustment_number', 'adjustment_date', 'warehouse', 'warehouse_name', 'notes',
                  'is_completed', 'status_label', 'completed_at', 'item_count', 'items', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'adjustment_number', 'is_completed', 'completed_at']
        extra_kwargs = {'warehouse': {'required': False}}

    def get_item_count(self, record):
        return len(record.items.all())

    def get_status_label(self, record):
        return 'Completed' if record.is_completed else 'Draft'

    def validate_items(self, items):
        ids = [item['id'] for item in items if 'id' in item]
        if self.instance is None and ids:
            raise serializers.ValidationError('New adjustment lines must not include existing IDs.')
        if len(set(ids)) != len(ids):
            raise serializers.ValidationError('Line IDs must be unique within the adjustment.')
        return items

    def validate(self, attrs):
        items = attrs.pop('items', None)
        if self.instance is None and items is None:
            raise serializers.ValidationError({'items': 'Add at least one product.'})
        attrs = super().validate(attrs)
        warehouse = attrs.get('warehouse', getattr(self.instance, 'warehouse', None))
        if warehouse and not warehouse.is_active and warehouse.pk != getattr(self.instance, 'warehouse_id', None):
            raise serializers.ValidationError({'warehouse': 'Choose an active warehouse.'})
        if (self.instance and 'warehouse' in attrs and warehouse.pk != self.instance.warehouse_id
                and StockCount.objects.filter(adjustment=self.instance).exists()):
            raise serializers.ValidationError({'warehouse': 'Use the warehouse from the stock count.'})
        if items is not None:
            attrs['items'] = items
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        items = validated_data.pop('items')
        record = super().create(validated_data)
        save_adjustment_items(record, items, record.create_by)
        return saved_adjustment_record(ADJUSTMENT_RECORDS, record.pk, items)

    @transaction.atomic
    def update(self, instance, validated_data):
        actor = self.context['request'].user
        self.instance = lock_editable_adjustment(instance.pk, warehouse_scope(actor))
        validated_data = self.validate(validated_data)
        items = validated_data.pop('items', None)
        record = super().update(self.instance, validated_data)
        if items is not None:
            save_adjustment_items(record, items, actor.get_username())
        return saved_adjustment_record(ADJUSTMENT_RECORDS, record.pk, items)


class AdjustmentCompleteSerializer(serializers.Serializer):
    adjustment_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    is_completed = serializers.BooleanField(default=True)

    def validate_is_completed(self, value):
        if not value:
            raise serializers.ValidationError('Set is_completed to true to complete the adjustment.')
        return value


# Stock counts


class StockCountCreateSerializer(serializers.Serializer):
    warehouse = serializers.IntegerField(min_value=1, max_value=9223372036854775807, source='warehouse_id')
    count_type = serializers.ChoiceField(choices=StockCount.Type.choices)
    category = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False, allow_null=True,
                                        source='category_id')
    brand = serializers.IntegerField(min_value=1, max_value=9223372036854775807, required=False, allow_null=True,
                                     source='brand_id')
    blind_count = serializers.BooleanField(default=False)


class StockCountSerializer(serializers.ModelSerializer):
    count_type_label = serializers.CharField(source='get_count_type_display')
    status_label = serializers.CharField(source='get_status_display')
    adjustment_number = serializers.SerializerMethodField()

    class Meta:
        model = StockCount
        fields = (
            'id', 'reference_no', 'warehouse', 'warehouse_name', 'count_type', 'count_type_label',
            'category', 'category_name', 'brand', 'brand_name', 'blind_count', 'total_items',
            'status', 'status_label', 'create_by', 'created_at', 'finalized_by', 'finalized_at', 'adjustment_number',
        )

    @cached_property
    def can_view_adjustment(self):
        return has_role_permissions(self.context['request'].user, ('warehouse.view_stockadjustment',))

    def get_adjustment_number(self, count):
        if count.adjustment_id and self.can_view_adjustment:
            return count.adjustment.adjustment_number
        return None


class InlineCountSerializer(serializers.Serializer):
    sku = serializers.CharField(max_length=64)
    counted_qty = serializers.DecimalField(max_digits=18, decimal_places=6, min_value=0)
    expected_qty = serializers.DecimalField(max_digits=18, decimal_places=6, min_value=0, required=False)


class StockCountFinalizeSerializer(serializers.Serializer):
    file = serializers.FileField(required=False)
    items = InlineCountSerializer(many=True, required=False, allow_empty=False)
    create_adjustment = serializers.BooleanField(default=False)
    post_adjustment = serializers.BooleanField(required=False, write_only=True)

    def validate(self, attrs):
        if attrs.pop('post_adjustment', False):
            raise serializers.ValidationError({'post_adjustment': 'Use create_adjustment to create a draft adjustment.'})
        if ('file' in attrs) == ('items' in attrs):
            raise serializers.ValidationError('Upload a CSV or submit inline counts. Choose one input method.')
        if 'file' in attrs:
            attrs['entries'] = parse_count_file(attrs['file'])
        else:
            attrs['entries'] = [
                CountEntry(number, row['sku'], row['counted_qty'], row.get('expected_qty'))
                for number, row in enumerate(attrs['items'], start=1)
            ]
        return attrs


# Warehouse activity reports


class ReportDateRange(serializers.Serializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)

    def validate(self, dates):
        if 'start_date' in dates and 'end_date' in dates and dates['end_date'] < dates['start_date']:
            raise serializers.ValidationError({'end_date': 'Choose an end date on or after the start date.'})
        return dates
