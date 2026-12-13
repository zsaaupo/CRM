from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied

from account.permissions import has_role_permissions
from accounting.models import ZERO, base_currency
from accounting.serializers import PaymentAccountField
from audit_log.services.services import bulk_create_with_audit, record_activities, record_activity
from common.models import TradeStatus
from common.serializers import (
    AUDIT_FIELDS, CatalogSerializer, NestedItemsValidationMixin, ReturnCompleteSerializer, model_validation_errors,
)
from common.services.returns import validate_stored_return_quantities
from inventory.models import RAW_MATERIAL_TYPE, Currency
from inventory.services.order_csv import order_csv_items
from people.models import Party
from warehouse.scope import WarehouseScopedSerializerMixin, lock_warehouse_scope, warehouse_scope
from .models import PurchaseOrder, PurchaseOrderItem, PurchaseReturn, PurchaseReturnItem
from .services.returns import (
    RETURN_WRITE, SOURCE_PERMISSIONS, ReturnCompleted, lock_return, received_orders, require_permissions,
    validate_items,
)
from .services.services import PurchaseBusy, lock_editable_purchase


class PurchaseOrderSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)
    supplier = serializers.PrimaryKeyRelatedField(
        queryset=Party.objects.filter(is_supplier=True), required=False, allow_null=True,
    )
    supplier_name = serializers.CharField(source='supplier.name', read_only=True, default=None)
    supplier_code = serializers.CharField(source='supplier.code', read_only=True, default=None)
    payment_account = PaymentAccountField()
    payment_account_name = serializers.CharField(source='payment_account.name', read_only=True, default=None)
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    status = serializers.SlugRelatedField(slug_field='code', queryset=TradeStatus.objects.all(), required=False)
    subtotal = serializers.DecimalField(max_digits=38, decimal_places=2, read_only=True)
    tax_total = serializers.DecimalField(max_digits=38, decimal_places=2, read_only=True)
    grand_total = serializers.DecimalField(max_digits=38, decimal_places=2, read_only=True)

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = lock_editable_purchase(instance.pk, self.context['request'].user)
        self.instance = instance
        return super().update(instance, self.validate(validated_data))

    class Meta:
        model = PurchaseOrder
        fields = [
            'id', 'order_number', 'supplier', 'supplier_name', 'supplier_code', 'order_date', 'expected_date', 'currency',
            'exchange_rate', 'status', 'warehouse', 'warehouse_name', 'payment_account', 'payment_account_name',
            'is_received', 'supplier_reference', 'shipping_cost', 'notes',
            'subtotal', 'tax_total', 'grand_total', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'order_number', 'is_received', 'subtotal', 'tax_total', 'grand_total']


class PurchaseOrderItemSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_parent_field = 'purchase_order'
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    unit_name = serializers.CharField(source='unit.name', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)
    net_amount = serializers.DecimalField(max_digits=38, decimal_places=2, read_only=True)
    tax_amount = serializers.DecimalField(max_digits=38, decimal_places=2, read_only=True)
    line_total = serializers.DecimalField(max_digits=38, decimal_places=2, read_only=True)

    @transaction.atomic
    def create(self, validated_data):
        lock_editable_purchase(validated_data['purchase_order'].pk, self.context['request'].user)
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        destination = validated_data.get('purchase_order')
        for pk in sorted({instance.purchase_order_id, destination.pk if destination else instance.purchase_order_id}):
            lock_editable_purchase(pk, self.context['request'].user)
        current = PurchaseOrderItem.objects.filter(pk=instance.pk).first()
        if current is None:
            raise NotFound('Purchase order item not found.')
        if current.purchase_order_id != instance.purchase_order_id:
            raise PurchaseBusy()
        self.instance = current
        return super().update(current, self.validate(validated_data))

    class Meta:
        model = PurchaseOrderItem
        fields = [
            'id', 'purchase_order', 'line_number', 'product', 'description', 'unit',
            'quantity', 'unit_price', 'discount_amount', 'rounding_adjustment', 'tax_rate', 'net_amount',
            'tax_amount', 'line_total', 'product_name', 'product_sku', 'unit_name', 'unit_code', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'net_amount', 'tax_amount', 'line_total']


class PurchaseOrderDetailSerializer(PurchaseOrderSerializer):
    currency_name = serializers.CharField(source='currency.name', read_only=True)
    status_name = serializers.CharField(source='status.name', read_only=True)
    payment_amount = serializers.DecimalField(
        source='original_payment_amount', max_digits=13, decimal_places=2, read_only=True,
    )

    class Meta(PurchaseOrderSerializer.Meta):
        fields = [*PurchaseOrderSerializer.Meta.fields, 'currency_name', 'status_name', 'payment_amount']


class PurchaseOrderItemFilterSerializer(serializers.Serializer):
    purchase_order = serializers.IntegerField(min_value=1, required=False)


class PurchaseReceiveSerializer(serializers.Serializer):
    purchase_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    is_received = serializers.BooleanField()

    def validate_is_received(self, value):
        if value is not True:
            raise serializers.ValidationError('Set is_received to true to receive the purchase.')
        return value


class PurchaseOrderLineSerializer(serializers.ModelSerializer):
    """Validate an unsaved line before its order exists."""
    id = serializers.IntegerField(required=False, min_value=1)

    class Meta:
        model = PurchaseOrderItem
        fields = ['id', 'line_number', 'product', 'description', 'unit', 'quantity', 'unit_price',
                  'discount_amount', 'tax_rate']

    def validate(self, attrs):
        attrs.setdefault('description', '')
        attrs.setdefault('discount_amount', Decimal('0'))
        attrs.setdefault('tax_rate', Decimal('0'))
        candidate = PurchaseOrderItem(**attrs)
        try:
            candidate.full_clean(exclude=['purchase_order', *AUDIT_FIELDS])
        except DjangoValidationError as exc:
            raise serializers.ValidationError(model_validation_errors(exc)) from exc
        return attrs


class PurchaseOrderCreateSerializer(NestedItemsValidationMixin, PurchaseOrderSerializer):
    items = PurchaseOrderLineSerializer(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(PurchaseOrderSerializer.Meta):
        fields = [*PurchaseOrderSerializer.Meta.fields, 'items']

    def validate_items(self, items):
        seen = set()
        errors = []
        for item in items:
            if self.instance is None and 'id' in item:
                raise serializers.ValidationError('New purchase items must not include existing IDs.')
            line_number = item['line_number']
            errors.append({'line_number': ['Line numbers must be unique within this purchase.']}
                          if line_number in seen else {})
            seen.add(line_number)
        if any(errors):
            raise serializers.ValidationError(errors)
        return items

    @transaction.atomic
    def create(self, validated_data):
        items = validated_data.pop('items', [])
        order = super().create(validated_data)
        for item in items:
            PurchaseOrderItem.objects.create(
                purchase_order=order, create_by=order.create_by, modified_by=order.modified_by, **item,
            )
        return order

    @transaction.atomic
    def update(self, instance, validated_data):
        order = lock_editable_purchase(instance.pk, self.context['request'].user)
        items = validated_data.pop('items', None)
        self.instance = order
        if items is not None:
            existing = {item.pk: item for item in order.items.all()}
            ids = [item['id'] for item in items if 'id' in item]
            if len(set(ids)) != len(ids) or any(pk not in existing for pk in ids):
                raise serializers.ValidationError({'items': ['Item IDs must be unique and belong to this purchase.']})
            request = self.context.get('request')
            removed = set(existing) - set(ids)
            changed = [item['id'] for item in items if 'id' in item and any(
                getattr(existing[item['id']], key + '_id' if key in ('product', 'unit') else key) !=
                (value.pk if key in ('product', 'unit') else value)
                for key, value in item.items() if key != 'id')]
            for action, needed in [('delete', bool(removed)), ('add', any('id' not in item for item in items)),
                                   ('change', bool(changed))]:
                if needed and request is not None and not has_role_permissions(request.user, (f'purchase.{action}_purchaseorderitem',)):
                    raise PermissionDenied(f'You do not have permission to {action} purchase order items.')
            order.items.filter(pk__in=removed).delete()
            # Free final line numbers before swaps, preserving IDs and creation audits.
            occupied = {existing[pk].line_number for pk in ids} | {item['line_number'] for item in items}
            temporary = 1
            for pk in changed:
                while temporary in occupied:
                    temporary += 1
                order.items.filter(pk=pk).update(line_number=temporary)
                occupied.add(temporary)
            actor = validated_data.get('modified_by', order.modified_by)
            for item in items:
                values = {key: value for key, value in item.items() if key != 'id'}
                if 'id' in item:
                    if item['id'] in changed:
                        order.items.filter(pk=item['id']).update(**values, modified_by=actor, updated_at=timezone.now())
                        record_activity(existing[item['id']], 'updated', actor=actor)
                else:
                    PurchaseOrderItem.objects.create(purchase_order=order, create_by=actor, modified_by=actor, **values)
        return super().update(order, validated_data)


class RawMaterialPurchaseSerializer(PurchaseOrderCreateSerializer):
    request_key = serializers.UUIDField(write_only=True)

    class Meta(PurchaseOrderCreateSerializer.Meta):
        fields = [*PurchaseOrderCreateSerializer.Meta.fields, 'request_key']

    def validate(self, attrs):
        request_key = attrs.pop('request_key')
        attrs = super().validate(attrs)
        if not attrs.get('warehouse'):
            raise serializers.ValidationError({'warehouse': 'Choose the receiving warehouse.'})
        items = attrs.get('items', [])
        if len(items) != 1 or items[0]['product'].product_type_id != RAW_MATERIAL_TYPE:
            raise serializers.ValidationError({'items': 'Choose one raw material to purchase.'})
        attrs['request_key'] = request_key
        return attrs


# ==============================================================================
# Purchase Order CSV Import (merged from imports.py)
# ==============================================================================

class PurchaseOrderCSVImportSerializer(PurchaseOrderCreateSerializer):
    items = None
    file = serializers.FileField(write_only=True)

    class Meta(PurchaseOrderCreateSerializer.Meta):
        fields = [*PurchaseOrderSerializer.Meta.fields, 'file']

    def validate(self, attrs):
        upload = attrs.pop('file', None)
        attrs = super().validate(attrs)
        if upload is not None:
            attrs['items'] = order_csv_items(upload, attrs['currency'].code, document='purchase',
                                             line_serializer=PurchaseOrderLineSerializer(), price_field='cost_price')
        return attrs


# ==============================================================================
# Purchase Returns (merged from return_api.py / api_views.py)
# ==============================================================================

class PurchaseReturnSerializer(CatalogSerializer):
    purchase_order_number = serializers.CharField(source='purchase_order.order_number', read_only=True)
    warehouse_name = serializers.CharField(source='purchase_order.warehouse.name', read_only=True, default=None)
    supplier_name = serializers.CharField(source='purchase_order.supplier.name', read_only=True, default=None)

    class Meta:
        model = PurchaseReturn
        fields = ['id', 'return_number', 'purchase_order', 'purchase_order_number', 'warehouse_name', 'supplier_name',
                  'return_date', 'notes', 'is_completed', 'completed_at', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'return_number', 'is_completed', 'completed_at']


class PurchaseReturnLineSerializer(serializers.ModelSerializer):
    line_number = serializers.IntegerField(source='purchase_order_item.line_number')
    product_name = serializers.CharField(source='purchase_order_item.product.name')
    product_sku = serializers.CharField(source='purchase_order_item.product.sku')
    unit_code = serializers.CharField(source='purchase_order_item.unit.code')

    class Meta:
        model = PurchaseReturnItem
        fields = ['id', 'purchase_order_item', 'line_number', 'product_name', 'product_sku', 'unit_code', 'quantity']


class PurchaseReturnDetailSerializer(PurchaseReturnSerializer):
    items = PurchaseReturnLineSerializer(many=True, read_only=True)
    refund_amount = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()

    class Meta(PurchaseReturnSerializer.Meta):
        fields = [*PurchaseReturnSerializer.Meta.fields, 'items', 'refund_amount', 'currency']

    def get_refund_amount(self, record):
        if not record.is_completed:
            return None
        payment = getattr(record, 'refund_payment', None)
        return format(payment.amount if payment else ZERO, '.2f')

    def get_currency(self, record):
        return base_currency()

    def get_fields(self):
        fields = super().get_fields()
        if not has_role_permissions(self.context['request'].user, ('purchase.view_purchasereturnitem',)):
            fields.pop('items')
        return fields


class ReturnItemInputSerializer(serializers.Serializer):
    purchase_order_item = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'))


class PurchaseReturnWriteSerializer(PurchaseReturnSerializer):
    items = ReturnItemInputSerializer(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(PurchaseReturnSerializer.Meta):
        fields = [*PurchaseReturnSerializer.Meta.fields, 'items']

    def get_fields(self):
        fields = super().get_fields()
        user = self.context['request'].user
        orders = received_orders(warehouse_scope(user))
        fields['purchase_order'].queryset = orders.filter(pk=self.instance.purchase_order_id) if self.instance else orders
        return fields

    def validate(self, attrs):
        if self.instance and self.instance.is_completed:
            raise ReturnCompleted()
        items = attrs.pop('items', None)
        user = self.context['request'].user
        order = attrs.get('purchase_order', self.instance.purchase_order if self.instance else None)
        if self.instance is None or items is not None:
            require_permissions(user, *SOURCE_PERMISSIONS)
        attrs = super().validate(attrs)
        if order and not order.warehouse.is_active:
            raise serializers.ValidationError({'purchase_order': 'Choose a received purchase from an active warehouse.'})
        if self.instance is None and items is None:
            raise serializers.ValidationError({'items': 'Add at least one return quantity.'})
        if items is not None:
            quantities = {line['purchase_order_item']: line['quantity'] for line in items}
            if len(quantities) != len(items):
                raise serializers.ValidationError({'items': 'Each original purchase line may appear once per return.'})
            validate_items(order, quantities)
            attrs['items'] = items
        return attrs

    @staticmethod
    def check_stored_quantities(record, expected):
        validate_stored_return_quantities(record.items.values_list('purchase_order_item_id', 'quantity'), expected)

    @transaction.atomic
    def create(self, validated_data):
        user = self.context['request'].user
        scope = lock_warehouse_scope(user)
        require_permissions(user, *RETURN_WRITE)
        order = received_orders(scope).filter(pk=validated_data['purchase_order'].pk).first()
        if order is None:
            raise serializers.ValidationError({'purchase_order': 'Choose a received purchase in your warehouse scope.'})
        validated_data['purchase_order'] = order
        values = self.validate(validated_data)
        items = values.pop('items')
        record = super().create(values)
        bulk_create_with_audit(PurchaseReturnItem.objects, [
            PurchaseReturnItem(purchase_return=record, purchase_order_item_id=item['purchase_order_item'], quantity=item['quantity'],
                               create_by=record.create_by, modified_by=record.modified_by) for item in items
        ])
        self.check_stored_quantities(record, {item['purchase_order_item']: item['quantity'] for item in items})
        return record

    @transaction.atomic
    def update(self, instance, validated_data):
        user = self.context['request'].user
        self.instance = current = lock_return(instance.pk, user)
        values = self.validate(validated_data)
        items = values.pop('items', None)
        if items is not None:
            expected = {row['purchase_order_item']: row['quantity'] for row in items}
            existing = {row.purchase_order_item_id: row for row in current.items.all()}
            added = expected.keys() - existing.keys()
            removed = existing.keys() - expected.keys()
            changed = {key for key in expected.keys() & existing.keys() if expected[key] != existing[key].quantity}
            permissions = tuple(f'purchase.{action}_purchasereturnitem' for action, rows in (
                ('add', added), ('change', changed), ('delete', removed),
            ) if rows)
            if permissions:
                require_permissions(user, *permissions)
            actor = user.get_username()
            if removed:
                current.items.filter(purchase_order_item_id__in=removed).delete()
            if added:
                bulk_create_with_audit(PurchaseReturnItem.objects, [
                    PurchaseReturnItem(purchase_return=current, purchase_order_item_id=key, quantity=expected[key],
                                       create_by=actor, modified_by=actor) for key in added
                ])
            if changed:
                now = timezone.now()
                for key in changed:
                    line = existing[key]
                    line.quantity = expected[key]
                    line.modified_by = actor
                    line.updated_at = now
                changed_lines = [existing[key] for key in changed]
                PurchaseReturnItem.objects.bulk_update(changed_lines, ['quantity', 'modified_by', 'updated_at'])
                record_activities(changed_lines, 'updated', actor=user, using=current._state.db)
            self.check_stored_quantities(current, expected)
        return super().update(current, values)
