from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from account.permissions import has_role_permissions
from accounting.models import ZERO as ACCOUNTING_ZERO, base_currency
from accounting.serializers import PaymentAccountField
from common.models import TradeStatus
from common.serializers import AUDIT_FIELDS, CatalogSerializer
from inventory.models import Currency
from inventory.services.order_csv import order_csv_items
from people.models import Party
from warehouse.models import WareHouse
from warehouse.scope import WarehouseScopedSerializerMixin, scoped_queryset, warehouse_scope

from .models import (
    Chalan, ChalanItem, Courier, Delivery, DeliveryStatus, DeliveryStatusUpdate, PackingSlip,
    SalesOrder, SalesOrderItem, SalesQuotation, SalesQuotationItem, SalesReturn, SalesReturnItem,
    quotation_valid_until,
)
from .permissions import CHALAN_ITEM_VIEW, ITEM_VIEW, PACKING_SLIP_VIEW, SOURCE_PERMISSIONS
from .services import (
    CENT, CHALAN_PRICE_FIELDS, ReturnCompleted, Status, available_actions, completed_orders,
    create_quotation, create_sales_return, lock_chalan, lock_order, replace_sales_lines,
    require_draft, require_editable_chalan, require_item_permission, require_return_permissions,
    save_chalan_items, update_quotation, update_sales_return, validate_dispatched_stock, validate_items,
)


POS_ZERO = Decimal('0.00')


def validate_input(serializer, data):
    instance = serializer(data=data)
    instance.is_valid(raise_exception=True)
    return instance.validated_data


# Sales orders


class SalesOrderSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)
    customer = serializers.PrimaryKeyRelatedField(
        queryset=Party.objects.filter(is_customer=True), required=False, allow_null=True,
    )
    customer_name = serializers.CharField(source='customer.name', read_only=True, default=None)
    customer_code = serializers.CharField(source='customer.code', read_only=True, default=None)
    payment_account = PaymentAccountField()
    payment_account_name = serializers.CharField(source='payment_account.name', read_only=True, default=None)
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    status = serializers.SlugRelatedField(slug_field='code', queryset=TradeStatus.objects.all(), required=False)
    subtotal = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    tax_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    grand_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)

    class Meta:
        model = SalesOrder
        fields = [
            'id', 'order_number', 'customer', 'customer_name', 'customer_code', 'order_date', 'expected_delivery_date', 'currency',
            'exchange_rate', 'status', 'warehouse', 'warehouse_name', 'payment_account', 'payment_account_name',
            'customer_reference',
            'billing_address', 'shipping_address', 'shipping_cost', 'notes', 'confirmed_at', 'fulfilled_at', 'is_completed',
            'subtotal', 'tax_total', 'grand_total', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'order_number', 'confirmed_at', 'fulfilled_at', 'is_completed',
                            'subtotal', 'tax_total', 'grand_total']

    @transaction.atomic
    def update(self, instance, validated_data):
        current = lock_order(instance.pk, self.context['request'].user)
        self.instance = current
        return super().update(current, self.validate(validated_data))


class SalesOrderItemSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    warehouse_parent_field = 'sales_order'
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    unit_name = serializers.CharField(source='unit.name', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)
    net_amount = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    tax_amount = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    line_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)

    class Meta:
        model = SalesOrderItem
        fields = [
            'id', 'sales_order', 'line_number', 'product', 'description', 'unit',
            'quantity', 'unit_price', 'discount_amount', 'tax_rate', 'net_amount',
            'tax_amount', 'line_total', 'product_name', 'product_sku', 'unit_name', 'unit_code', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'net_amount', 'tax_amount', 'line_total']

    def validate_sales_order(self, value):
        if self.instance and value.pk != self.instance.sales_order_id:
            raise serializers.ValidationError('An existing item cannot be moved to another order.')
        return value

    @transaction.atomic
    def create(self, validated_data):
        lock_order(validated_data['sales_order'].pk, self.context['request'].user)
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        lock_order(instance.sales_order_id, self.context['request'].user)
        try:
            current = SalesOrderItem.objects.get(pk=instance.pk)
        except SalesOrderItem.DoesNotExist as exc:
            raise NotFound('Sales order item not found.') from exc
        self.instance = current
        return super().update(current, self.validate(validated_data))


class SalesOrderDetailSerializer(SalesOrderSerializer):
    currency_name = serializers.CharField(source='currency.name', read_only=True)
    status_name = serializers.CharField(source='status.name', read_only=True)

    class Meta(SalesOrderSerializer.Meta):
        fields = [*SalesOrderSerializer.Meta.fields, 'currency_name', 'status_name']


class SalesOrderItemFilterSerializer(serializers.Serializer):
    sales_order = serializers.IntegerField(min_value=1, required=False)


class SaleCompleteSerializer(serializers.Serializer):
    sale_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    is_completed = serializers.BooleanField(required=True)

    def validate_is_completed(self, value):
        if value is not True:
            raise serializers.ValidationError('This field must be true to complete the sale.')
        return value


class SalesOrderLineSerializer(serializers.ModelSerializer):
    """Validate an unsaved line before its order exists."""

    parent_field = 'sales_order'
    id = serializers.IntegerField(required=False, min_value=1)

    class Meta:
        model = SalesOrderItem
        fields = ['id', 'line_number', 'product', 'description', 'unit', 'quantity', 'unit_price',
                  'discount_amount', 'tax_rate']

    def validate(self, attrs):
        for field in ('discount_amount', 'tax_rate'):
            attrs.setdefault(field, 0)
        attrs.setdefault('description', '')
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


class SalesOrderCreateSerializer(SalesOrderSerializer):
    items = SalesOrderLineSerializer(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(SalesOrderSerializer.Meta):
        fields = [*SalesOrderSerializer.Meta.fields, 'items']

    def validate_items(self, items):
        seen = set()
        errors = []
        for item in items:
            if self.instance is None and 'id' in item:
                raise serializers.ValidationError('New order items must not include existing IDs.')
            line_number = item['line_number']
            errors.append({'line_number': ['Line numbers must be unique within this sale.']}
                          if line_number in seen else {})
            seen.add(line_number)
        if any(errors):
            raise serializers.ValidationError(errors)
        return items

    def validate(self, attrs):
        # Items are a separate model, not a writable reverse relation on the header.
        items = attrs.pop('items', None)
        attrs = super().validate(attrs)
        if items is not None:
            attrs['items'] = items
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        items = validated_data.pop('items', [])
        if items:
            require_item_permission(self.context.get('request'), 'add')
        order = super().create(validated_data)
        for item in items:
            SalesOrderItem.objects.create(
                sales_order=order, create_by=order.create_by, modified_by=order.modified_by, **item,
            )
        return order

    @transaction.atomic
    def update(self, instance, validated_data):
        order = lock_order(instance.pk, self.context['request'].user)
        items = validated_data.pop('items', None)
        self.instance = order
        validated_data = self.validate(validated_data)
        if items is not None:
            request = self.context.get('request')
            actor = validated_data.get('modified_by', order.modified_by)
            replace_sales_lines(order, items, actor, lambda action: require_item_permission(request, action))
        return super().update(order, validated_data)


class SalesOrderCSVImportSerializer(SalesOrderCreateSerializer):
    items = None
    file = serializers.FileField(write_only=True)

    class Meta(SalesOrderCreateSerializer.Meta):
        fields = [*SalesOrderSerializer.Meta.fields, 'file']

    def validate(self, attrs):
        upload = attrs.pop('file', None)
        attrs = super().validate(attrs)
        if upload is not None:
            attrs['items'] = order_csv_items(upload, attrs['currency'].code, document='sale',
                                             line_serializer=SalesOrderLineSerializer(),
                                             price_field='sale_price', tax_field='product_tax')
        return attrs


# Chalans & packing slips


class ChalanSerializer(WarehouseScopedSerializerMixin, CatalogSerializer):
    customer = serializers.PrimaryKeyRelatedField(queryset=Party.objects.filter(is_customer=True))
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    customer_code = serializers.CharField(source='customer.code', read_only=True)
    warehouse = serializers.PrimaryKeyRelatedField(queryset=WareHouse.objects.all(), required=False)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all(), required=False)
    is_delivered = serializers.BooleanField(read_only=True)
    stock_in_transit = serializers.BooleanField(read_only=True)
    is_delete_locked = serializers.BooleanField(read_only=True)
    subtotal = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    tax_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    grand_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)

    class Meta:
        model = Chalan
        fields = [
            'id', 'chalan_number', 'customer', 'customer_name', 'customer_code', 'warehouse', 'warehouse_name',
            'chalan_date', 'expected_delivery_date', 'customer_reference', 'recipient_name', 'recipient_phone',
            'shipping_address', 'notes', 'currency', 'exchange_rate', 'shipping_cost',
            'subtotal', 'tax_total', 'grand_total', 'is_delivered', 'stock_in_transit', 'is_delete_locked', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = [*AUDIT_FIELDS, 'chalan_number']

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.instance, Chalan):
            fields['customer'].queryset = Party.all_objects.filter(
                Q(is_customer=True, is_deleted=False) | Q(pk=self.instance.customer_id),
            )
        return fields

    def validate(self, attrs):
        currency = attrs.get('currency')
        if currency and (self.instance is None or currency.code != self.instance.currency_id):
            if 'exchange_rate' not in attrs:
                if currency.code != base_currency():
                    raise serializers.ValidationError({'exchange_rate': 'Enter an exchange rate for this currency.'})
                attrs['exchange_rate'] = Decimal('1')
        return super().validate(attrs)


class ChalanItemSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    unit_code = serializers.CharField(source='unit.code', read_only=True)
    net_amount = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    tax_amount = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    line_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)

    class Meta:
        model = ChalanItem
        fields = ['id', 'line_number', 'product', 'unit', 'quantity', 'description', *CHALAN_PRICE_FIELDS,
                  'net_amount', 'tax_amount', 'line_total',
                  'product_name', 'product_sku', 'unit_code', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS[1:]

    def validate(self, attrs):
        attrs.setdefault('description', '')
        candidate = ChalanItem(**{name: value for name, value in attrs.items() if name != 'id'})
        excluded = ['chalan', *AUDIT_FIELDS]
        if 'id' in attrs:
            excluded.extend(field for field in CHALAN_PRICE_FIELDS if field not in attrs)
        try:
            candidate.full_clean(exclude=excluded)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc
        return attrs


class ChalanDetailSerializer(ChalanSerializer):
    items = ChalanItemSerializer(many=True, read_only=True)

    class Meta(ChalanSerializer.Meta):
        fields = [*ChalanSerializer.Meta.fields, 'items']

    def get_fields(self):
        fields = super().get_fields()
        if not has_role_permissions(self.context['request'].user, CHALAN_ITEM_VIEW):
            fields.pop('items')
        return fields


class ChalanWriteSerializer(ChalanSerializer):
    items = ChalanItemSerializer(many=True, allow_empty=False, write_only=True)

    class Meta(ChalanSerializer.Meta):
        fields = [*ChalanSerializer.Meta.fields, 'items']

    def validate_items(self, items):
        if self.instance is None and any('id' in item for item in items):
            raise serializers.ValidationError('New Chalan items must not include existing IDs.')
        numbers = {item['line_number'] for item in items}
        if len(numbers) != len(items):
            raise serializers.ValidationError('Line numbers must be unique within this Chalan.')
        return items

    def validate(self, attrs):
        if self.instance is not None:
            require_editable_chalan(self.instance)
        items = attrs.pop('items', None)
        attrs = super().validate(attrs)
        if items is not None:
            attrs['items'] = items
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        items = validated_data.pop('items')
        chalan = super().create(validated_data)
        save_chalan_items(chalan, items, self.context['request'].user, chalan.create_by)
        return chalan

    @transaction.atomic
    def update(self, instance, validated_data):
        self.instance = current = lock_chalan(warehouse_scope(self.context['request'].user), pk=instance.pk)
        values = self.validate(validated_data)
        items = values.pop('items', None)
        if current.stock_in_transit:
            validate_dispatched_stock(current, values, items)
        chalan = super().update(current, values)
        if items is not None:
            save_chalan_items(chalan, items, self.context['request'].user, chalan.modified_by)
        return chalan


class PackingSlipSerializer(serializers.ModelSerializer):
    chalan_number = serializers.CharField(source='chalan.chalan_number', read_only=True)
    customer_name = serializers.CharField(source='chalan.customer.name', read_only=True)
    warehouse_name = serializers.CharField(source='chalan.warehouse.name', read_only=True)

    class Meta:
        model = PackingSlip
        fields = ('id', 'slip_number', 'chalan', 'chalan_number', 'customer_name', 'warehouse_name', 'created_at')
        read_only_fields = fields


# Couriers & deliveries


class CourierSerializer(CatalogSerializer):
    class Meta:
        model = Courier
        fields = ['id', 'name', 'contact_person', 'phone', 'email', 'is_active', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS


class DeliverySerializer(serializers.ModelSerializer):
    chalan_number = serializers.CharField(source='chalan.chalan_number', read_only=True)
    customer_name = serializers.CharField(source='chalan.customer.name', read_only=True)
    warehouse_name = serializers.CharField(source='chalan.warehouse.name', read_only=True)
    courier_name = serializers.CharField(source='courier.name', read_only=True)
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = Delivery
        fields = ['id', 'chalan', 'chalan_number', 'customer_name', 'warehouse_name', 'courier', 'courier_name',
                  'tracking_number', 'status', 'status_label', 'stock_deducted_at', *AUDIT_FIELDS[1:]]
        read_only_fields = fields


class DeliveryStatusUpdateSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = DeliveryStatusUpdate
        fields = ('id', 'status', 'status_label', 'note', 'created_at', 'create_by')
        read_only_fields = fields


class DeliveryDetailSerializer(DeliverySerializer):
    status_updates = DeliveryStatusUpdateSerializer(many=True, read_only=True)
    packing_slip = serializers.IntegerField(source='chalan.packing_slip.pk', read_only=True, default=None)
    packing_slip_number = serializers.CharField(source='chalan.packing_slip.slip_number', read_only=True, default=None)
    payment_account_name = serializers.CharField(source='chalan.delivery_payment.account.name', read_only=True, default=None)
    payment_amount = serializers.DecimalField(source='chalan.delivery_payment.amount', max_digits=15, decimal_places=4,
                                              read_only=True, default=None)
    payment_currency = serializers.CharField(source='chalan.delivery_payment.account.currency', read_only=True, default=None)

    class Meta(DeliverySerializer.Meta):
        fields = [*DeliverySerializer.Meta.fields, 'status_updates', 'packing_slip', 'packing_slip_number',
                  'payment_account_name', 'payment_amount', 'payment_currency']
        read_only_fields = fields

    def get_fields(self):
        fields = super().get_fields()
        if not has_role_permissions(self.context['request'].user, PACKING_SLIP_VIEW):
            fields.pop('packing_slip')
            fields.pop('packing_slip_number')
        return fields


class DeliveryAssignmentSerializer(serializers.Serializer):
    courier = serializers.PrimaryKeyRelatedField(queryset=Courier.objects.all())
    tracking_number = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')


class DeliveryTransitionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=DeliveryStatus.choices)
    expected_status = serializers.ChoiceField(choices=DeliveryStatus.choices, required=False)
    payment_account = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')


# Sales quotations


class QuotationSerializer(CatalogSerializer):
    customer_name = serializers.SerializerMethodField()
    warehouse_name = serializers.SerializerMethodField()
    status_name = serializers.SerializerMethodField()
    is_locked = serializers.SerializerMethodField()
    subtotal = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    tax_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)
    grand_total = serializers.DecimalField(max_digits=40, decimal_places=4, read_only=True)

    class Meta:
        model = SalesQuotation
        fields = [
            'id', 'quotation_number', 'customer', 'customer_name', 'warehouse', 'warehouse_name', 'order_date',
            'valid_until', 'expected_delivery_date', 'currency', 'exchange_rate', 'customer_reference',
            'billing_address', 'shipping_address', 'shipping_cost', 'notes', 'terms', 'status', 'status_name', 'is_locked',
            'issued_at', 'issued_by', 'responded_at', 'responded_by', 'subtotal', 'tax_total', 'grand_total', *AUDIT_FIELDS[1:],
        ]
        read_only_fields = AUDIT_FIELDS

    def get_customer_name(self, quotation):
        return quotation.issued_document['cards'][0]['name'] if quotation.issued_document else quotation.customer.name

    def get_warehouse_name(self, quotation):
        return quotation.issued_document['cards'][1]['name'] if quotation.issued_document else quotation.warehouse.name

    def get_status_name(self, quotation):
        return 'Expired' if quotation.is_expired else quotation.get_status_display()

    def get_is_locked(self, quotation):
        return quotation.status != Status.DRAFT


class QuotationItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name')
    product_sku = serializers.CharField(source='product.sku')
    unit_code = serializers.CharField(source='unit.code')
    unit_name = serializers.CharField(source='unit.name')
    line_total = serializers.DecimalField(max_digits=40, decimal_places=4)

    class Meta:
        model = SalesQuotationItem
        fields = ['id', 'line_number', 'product', 'product_name', 'product_sku', 'unit', 'unit_code', 'unit_name',
                  'quantity', 'unit_price', 'discount_amount', 'tax_rate', 'description', 'line_total']


class QuotationDetailSerializer(QuotationSerializer):
    items = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()
    sales_order_url = serializers.SerializerMethodField()
    revised_from_url = serializers.SerializerMethodField()

    class Meta(QuotationSerializer.Meta):
        fields = [*QuotationSerializer.Meta.fields, 'items', 'actions', 'sales_order_url', 'revised_from_url']

    def get_fields(self):
        fields = super().get_fields()
        if not has_role_permissions(self.context['request'].user, ITEM_VIEW):
            fields.pop('items')
        return fields

    def get_items(self, quotation):
        items = QuotationItemSerializer(quotation.items.all(), many=True).data
        if quotation.issued_document:
            saved_rows = {row['number']: row for row in quotation.issued_document['rows']}
            for item in items:
                saved = saved_rows[item['line_number']]
                item.update(product_name=saved['name'], product_sku=saved['sku'], unit_code=saved['unit'])
        return items

    def get_actions(self, quotation):
        return available_actions(quotation, self.context['request'].user)

    def get_sales_order_url(self, quotation):
        user = self.context['request'].user
        if quotation.sales_order_id and has_role_permissions(user, ('sale.view_salesorder',)):
            orders = scoped_queryset(SalesOrder.objects.filter(pk=quotation.sales_order_id), warehouse_scope(user))
            if orders.exists():
                return reverse('sale_pages:sale-detail', args=[quotation.sales_order_id])
        return None

    def get_revised_from_url(self, quotation):
        if quotation.revised_from_id:
            records = SalesQuotation.objects.filter(pk=quotation.revised_from_id)
            if scoped_queryset(records, warehouse_scope(self.context['request'].user)).exists():
                return reverse('sale_pages:quotation-detail', args=[quotation.revised_from_id])
        return None


class QuotationLineInput(SalesOrderLineSerializer):
    parent_field = 'quotation'

    class Meta(SalesOrderLineSerializer.Meta):
        model = SalesQuotationItem


class QuotationWriteSerializer(WarehouseScopedSerializerMixin, QuotationSerializer):
    customer = serializers.PrimaryKeyRelatedField(queryset=Party.objects.filter(is_customer=True, is_active=True))
    warehouse = serializers.PrimaryKeyRelatedField(queryset=WareHouse.objects.filter(is_active=True), required=False)
    currency = serializers.SlugRelatedField(slug_field='code', queryset=Currency.objects.all())
    items = QuotationLineInput(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(QuotationSerializer.Meta):
        fields = [*QuotationSerializer.Meta.fields, 'items']

    def validate(self, attrs):
        if self.instance:
            require_draft(self.instance)
        elif 'valid_until' not in attrs:
            try:
                attrs['valid_until'] = quotation_valid_until(attrs.get('order_date'))
            except OverflowError as exc:
                raise serializers.ValidationError({'valid_until': 'Enter a validity date.'}) from exc
        items = attrs.pop('items', None)
        attrs = super().validate(attrs)
        if items is None:
            if self.instance is None:
                raise serializers.ValidationError({'items': 'Add at least one product.'})
            return attrs
        if self.instance is None and any('id' in item for item in items):
            raise serializers.ValidationError({'items': 'New quotation lines cannot include existing IDs.'})
        if len({item['line_number'] for item in items}) != len(items):
            raise serializers.ValidationError({'items': 'Line numbers must be unique within a quotation.'})
        return {**attrs, 'items': items}

    def create(self, validated_data):
        return create_quotation(
            self.context['request'].user,
            validated_data,
            self.validate,
            lambda values: super(QuotationWriteSerializer, self).create(values),
        )

    def update(self, instance, validated_data):
        def set_instance(quotation):
            self.instance = quotation

        return update_quotation(
            instance,
            self.context['request'].user,
            validated_data,
            set_instance,
            self.validate,
            lambda quotation, values: super(QuotationWriteSerializer, self).update(quotation, values),
        )


# Sales returns


class SalesReturnSerializer(CatalogSerializer):
    sales_order_number = serializers.CharField(source='sales_order.order_number', read_only=True)
    warehouse_name = serializers.CharField(source='sales_order.warehouse.name', read_only=True, default=None)
    customer_name = serializers.CharField(source='sales_order.customer.name', read_only=True, default=None)

    class Meta:
        model = SalesReturn
        fields = ['id', 'return_number', 'sales_order', 'sales_order_number', 'warehouse_name', 'customer_name',
                  'return_date', 'notes', 'is_completed', 'completed_at', *AUDIT_FIELDS[1:]]
        read_only_fields = [*AUDIT_FIELDS, 'return_number', 'is_completed', 'completed_at']


class SalesReturnLineSerializer(serializers.ModelSerializer):
    line_number = serializers.IntegerField(source='sales_order_item.line_number')
    product_name = serializers.CharField(source='sales_order_item.product.name')
    product_sku = serializers.CharField(source='sales_order_item.product.sku')
    unit_code = serializers.CharField(source='sales_order_item.unit.code')

    class Meta:
        model = SalesReturnItem
        fields = ['id', 'sales_order_item', 'line_number', 'product_name', 'product_sku', 'unit_code', 'quantity']


class SalesReturnDetailSerializer(SalesReturnSerializer):
    items = SalesReturnLineSerializer(many=True, read_only=True)
    refund_amount = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()

    class Meta(SalesReturnSerializer.Meta):
        fields = [*SalesReturnSerializer.Meta.fields, 'items', 'refund_amount', 'currency']

    def get_refund_amount(self, record):
        if not record.is_completed:
            return None
        amounts = record.refund_payments.values_list('amount', flat=True)
        stored = record.giftcardtransaction_set.filter(kind='refund').values_list('amount', flat=True)
        return format(sum(amounts, ACCOUNTING_ZERO) + sum(stored, ACCOUNTING_ZERO), '.4f')

    def get_currency(self, record):
        return base_currency()

    def get_fields(self):
        fields = super().get_fields()
        if not has_role_permissions(self.context['request'].user, ('sale.view_salesreturnitem',)):
            fields.pop('items')
        return fields


class ReturnItemInputSerializer(serializers.Serializer):
    sales_order_item = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=6, min_value=Decimal('0.000001'))


class SalesReturnWriteSerializer(SalesReturnSerializer):
    items = ReturnItemInputSerializer(many=True, required=False, allow_empty=False, write_only=True)

    class Meta(SalesReturnSerializer.Meta):
        fields = [*SalesReturnSerializer.Meta.fields, 'items']

    def get_fields(self):
        fields = super().get_fields()
        user = self.context['request'].user
        orders = completed_orders(warehouse_scope(user))
        fields['sales_order'].queryset = orders.filter(pk=self.instance.sales_order_id) if self.instance else orders
        return fields

    def validate(self, attrs):
        if self.instance and self.instance.is_completed:
            raise ReturnCompleted()
        items = attrs.pop('items', None)
        user = self.context['request'].user
        order = attrs.get('sales_order', self.instance.sales_order if self.instance else None)
        if self.instance is None or items is not None:
            require_return_permissions(user, *SOURCE_PERMISSIONS)
        attrs = super().validate(attrs)
        if order and not order.warehouse.is_active:
            raise serializers.ValidationError({'sales_order': 'Choose a completed sale from an active warehouse.'})
        if self.instance is None and items is None:
            raise serializers.ValidationError({'items': 'Add at least one return quantity.'})
        if items is not None:
            quantities = {line['sales_order_item']: line['quantity'] for line in items}
            if len(quantities) != len(items):
                raise serializers.ValidationError({'items': 'Each original sale line may appear once per return.'})
            validate_items(order, quantities)
            attrs['items'] = items
        return attrs

    def create(self, validated_data):
        return create_sales_return(
            self.context['request'].user,
            validated_data,
            self.validate,
            lambda values: super(SalesReturnWriteSerializer, self).create(values),
        )

    def update(self, instance, validated_data):
        def set_instance(current):
            self.instance = current

        return update_sales_return(
            instance,
            self.context['request'].user,
            validated_data,
            set_instance,
            self.validate,
            lambda current, values: super(SalesReturnWriteSerializer, self).update(current, values),
        )


class ReturnCompleteSerializer(serializers.Serializer):
    return_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    is_completed = serializers.BooleanField()

    def validate_is_completed(self, value):
        if not value:
            raise serializers.ValidationError('This field must be true to complete the return.')
        return value


# Point of sale


class LineInput(serializers.Serializer):
    product = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(14, 6, min_value=Decimal('.000001'))
    unit_discount = serializers.DecimalField(12, 4, min_value=POS_ZERO, default=Decimal('0.0000'))


class CartInput(serializers.Serializer):
    warehouse = serializers.IntegerField(min_value=1)
    customer = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    date = serializers.DateField(default=timezone.localdate)
    items = LineInput(many=True, allow_empty=False, max_length=200)
    discount_type = serializers.ChoiceField(('flat', 'percentage'), default='flat')
    discount = serializers.DecimalField(12, 2, min_value=POS_ZERO, default=POS_ZERO)
    coupon = serializers.CharField(max_length=40, allow_blank=True, default='')
    shipping = serializers.DecimalField(12, 2, min_value=POS_ZERO, default=POS_ZERO)
    tax_rate = serializers.DecimalField(7, 4, min_value=POS_ZERO, max_value=Decimal(100), allow_null=True, default=None)

    def validate(self, data):
        if data['date'] > timezone.localdate():
            raise serializers.ValidationError('A sale date cannot be in the future.')
        if data['discount_type'] == 'percentage' and data['discount'] > 100:
            raise serializers.ValidationError('Percentage discount cannot exceed 100%.')
        if len({line['product'] for line in data['items']}) != len(data['items']):
            raise serializers.ValidationError('Combine duplicate products into one line.')
        data['coupon'] = data['coupon'].upper()
        return data


class TenderInput(serializers.Serializer):
    method = serializers.ChoiceField(('cash', 'card', 'cheque', 'gift_card', 'deposit'))
    amount = serializers.DecimalField(13, 2, min_value=CENT)
    account = serializers.IntegerField(min_value=1, allow_null=True, default=None)
    received = serializers.DecimalField(13, 2, min_value=POS_ZERO, allow_null=True, default=None)
    card_no = serializers.RegexField(r'^[0-9]{16}$', required=False)
    reference = serializers.CharField(max_length=100, default='', allow_blank=True)


class TicketInput(serializers.Serializer):
    key = serializers.UUIDField()
    revision = serializers.IntegerField(min_value=0, default=0)
    cart = CartInput()


class CheckoutInput(TicketInput):
    quote = serializers.CharField(max_length=64)
    tenders = TenderInput(many=True, max_length=12, allow_empty=True)
