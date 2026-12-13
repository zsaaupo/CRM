"""Atomic warehouse transfers, stock valuation, and transfer file helpers."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from audit_log.services.services import record_activity
from common.csv_files import (
    MAX_PRODUCT_CSV_BYTES as MAX_TRANSFER_CSV_BYTES,
    MAX_PRODUCT_CSV_ERRORS as MAX_TRANSFER_CSV_ERRORS,
    MAX_PRODUCT_CSV_ROWS as MAX_TRANSFER_CSV_ROWS,
    csv_response,
    read_product_csv,
)
from inventory.models import Product

from ..models import Stock, WareHouse, WarehouseTransfer, WarehouseTransferItem
from ..scope import all_warehouse_access, check_warehouse, is_lock_or_deadlock, lock_warehouse_scope
from .stock import decrement_stock_if_available, verify_stored_stock_quantity


MAX_STOCK_QUANTITY = Decimal('999999999999.999999')
TRANSFER_CSV_HEADERS = ('sku', 'quantity')


def transfer_csv_template():
    return csv_response('warehouse-transfer-template.csv', TRANSFER_CSV_HEADERS, ())


def parse_transfer_rows(upload):
    """Return the CSV line number, SKU and quantity for each product row."""
    rows = read_product_csv(upload, TRANSFER_CSV_HEADERS, document='transfer')
    return [(line, row['sku'], row['quantity']) for line, row in rows]


def parse_transfer_csv_items(upload, quantity_field):
    rows = parse_transfer_rows(upload)
    sku_length = Product._meta.get_field('sku').max_length
    skus = {sku for _, sku, _ in rows if 0 < len(sku) <= sku_length}
    products = Product.objects.filter(has_variants=False).select_related('unit').in_bulk(skus, field_name='sku')
    items, errors = [], []
    for line_number, (row, sku, raw_quantity) in enumerate(rows, start=1):
        product = products.get(sku)
        if not product:
            message = f'Unknown SKU {sku!r}.' if sku in skus else f'Enter a SKU of up to {sku_length} characters.'
            errors.append(f'Row {row}: {message}')
        else:
            try:
                quantity = quantity_field.run_validation(raw_quantity)
            except serializers.ValidationError as exc:
                errors.append(f'Row {row}, quantity: {" ".join(exc.detail)}')
            else:
                items.append({'line_number': line_number, 'product': product, 'unit': product.unit, 'quantity': quantity})
        if len(errors) == MAX_TRANSFER_CSV_ERRORS:
            break
    if errors:
        raise ValidationError(errors)
    return items


def deduct_stock(warehouse, quantities, products, actor, now):
    for product_id, quantity in sorted(quantities.items()):
        stock = Stock.objects.select_for_update().filter(warehouse=warehouse, product_id=product_id).first()
        if stock is None or stock.quantity < quantity:
            raise ValidationError({'quantity': f'Insufficient stock for {products[product_id].sku} in {warehouse.name}.'})
        expected = stock.quantity - quantity
        updated = decrement_stock_if_available(stock.pk, quantity, username=actor.get_username(), now=now)
        if not updated:
            raise ValidationError({'quantity': f'Insufficient stock for {products[product_id].sku}.'})
        verify_stored_stock_quantity(
            stock, expected, message='The database cannot store this resulting stock quantity accurately.',
        )
        record_activity(stock, 'stock_changed', actor=actor)


def restock(warehouse, quantities, user, now):
    username = user.get_username()
    for product_id, quantity in sorted(quantities.items()):
        if quantity > MAX_STOCK_QUANTITY:
            raise ValidationError({'quantity': 'The combined returned quantity exceeds the stock limit.'})
        stock, _ = Stock.objects.select_for_update().get_or_create(
            warehouse=warehouse, product_id=product_id,
            defaults={'quantity': Decimal('0'), 'create_by': username, 'modified_by': username},
        )
        expected = stock.quantity + quantity
        updated = Stock.objects.filter(pk=stock.pk, quantity__lte=MAX_STOCK_QUANTITY - quantity).update(
            quantity=F('quantity') + quantity, updated_at=now, modified_by=username)
        if not updated:
            raise ValidationError({'quantity': 'Completing this return would exceed the warehouse stock limit.'})
        stock.refresh_from_db(fields=['quantity'])
        if stock.quantity != expected:
            raise ValidationError({'quantity': 'The database cannot store the resulting stock quantity accurately.'})
        record_activity(stock, 'stock_changed', actor=user)


def stock_chart_summary(scope, requested_warehouse):
    stocks = Stock.objects.filter(quantity__gt=0)
    if all_warehouse_access(scope):
        warehouse = None
        if requested_warehouse is not None:
            warehouse = get_object_or_404(WareHouse.objects.only('pk', 'name'), pk=requested_warehouse)
            stocks = stocks.filter(warehouse_id=warehouse.pk)
    else:
        warehouse = scope.warehouse
        if requested_warehouse is not None and requested_warehouse != warehouse.pk:
            raise NotFound('Warehouse not found.')
        stocks = stocks.filter(warehouse_id=warehouse.pk)

    stock_summary = stocks.aggregate(
        total_items=Count('product_id', distinct=True),
        total_quantity=Sum('quantity'),
        quantity_unit_count=Count('product__unit_id', distinct=True),
    )
    amount_field = DecimalField(max_digits=38, decimal_places=10)
    grouped_stock = stocks.values(
        'product__currency__code', 'product__currency__exchange_rate',
    ).annotate(
        sale_value=Sum(ExpressionWrapper(
            F('quantity') * F('product__sale_price'), output_field=amount_field,
        )),
        cost_value=Sum(ExpressionWrapper(
            F('quantity') * F('product__cost_price'), output_field=amount_field,
        )),
    ).order_by('product__currency__code')

    missing_currencies = set()
    sale_total = Decimal('0')
    cost_total = Decimal('0')
    with localcontext() as context:
        context.prec = 50
        for row in grouped_stock:
            currency_code = row['product__currency__code']
            rate = row['product__currency__exchange_rate']
            if currency_code == settings.INVENTORY_BASE_CURRENCY:
                rate = Decimal('1')
            elif rate is None:
                missing_currencies.add(currency_code)
                continue
            sale_total += Decimal(row['sale_value'] or 0) * rate
            cost_total += Decimal(row['cost_value'] or 0) * rate

    total_price = sale_total.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    total_cost = cost_total.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    total_profit = total_price - total_cost

    return {
        'currency': settings.INVENTORY_BASE_CURRENCY,
        'warehouse': {'id': warehouse.pk, 'name': warehouse.name} if warehouse else None,
        'warehouse_label': warehouse.name if warehouse else 'All branches',
        'total_items': stock_summary['total_items'],
        'total_quantity': format(
            (stock_summary['total_quantity'] or Decimal('0')).quantize(
                Decimal('0.000001'), rounding=ROUND_HALF_UP,
            ),
            'f',
        ),
        'quantity_unit_count': stock_summary['quantity_unit_count'],
        'totals': {
            'stock_value_by_price': format(total_price, 'f'),
            'stock_value_by_cost': format(total_cost, 'f'),
            'estimated_profit': format(total_profit, 'f'),
        },
        'missing_exchange_rate_currencies': sorted(missing_currencies),
    }


class TransferCompleted(APIException):
    status_code = 409
    default_detail = 'Completed transfers are read-only and cannot be changed or deleted.'
    default_code = 'transfer_completed'


class TransferBusy(APIException):
    status_code = 409
    default_detail = 'This transfer or its stock is being updated. Retry the request; a transfer only moves stock once.'
    default_code = 'transfer_busy'


def transfer_queryset(queryset, scope, *, write=False):
    if all_warehouse_access(scope):
        return queryset
    source = Q(source_warehouse_id=scope.warehouse_id)
    destination = Q(destination_warehouse_id=scope.warehouse_id)
    return queryset.filter(source & destination if write else source | destination)


def require_transfer_permission(actor, action):
    if not has_role_permissions(actor, (f'warehouse.{action}_warehousetransfer',)):
        raise PermissionDenied(f'Your role does not have permission to {action} warehouse transfers.')


def check_transfer_warehouses(scope, source_id, destination_id):
    check_warehouse(scope, source_id)
    check_warehouse(scope, destination_id)


def lock_transfer(pk, actor, action='change'):
    """Call inside atomic; serialize edits/deletes with completion and scope changes."""
    scope = lock_warehouse_scope(actor)
    require_transfer_permission(actor, action)
    records = transfer_queryset(WarehouseTransfer.objects.all(), scope, write=True)
    records.filter(pk=pk, is_completed=False).update(is_completed=False)
    try:
        record = records.select_for_update().get(pk=pk)
    except WarehouseTransfer.DoesNotExist as exc:
        raise NotFound('Warehouse transfer not found.') from exc
    if record.is_completed:
        raise TransferCompleted()
    return record


def replace_transfer_lines(record, items, actor_username):
    existing = {item.pk: item for item in record.items.all()}
    ids = [item['id'] for item in items if 'id' in item]
    if any(pk not in existing for pk in ids):
        raise ValidationError({'items': 'Every item ID must belong to this transfer.'})
    record.items.filter(pk__in=set(existing) - set(ids)).delete()
    changed = {
        item['id'] for item in items
        if 'id' in item and any(
            getattr(existing[item['id']], key + '_id' if key in ('product', 'unit') else key)
            != (value.pk if key in ('product', 'unit') else value)
            for key, value in item.items() if key != 'id'
        )
    }
    # Temporary line numbers allow swaps while preserving item IDs and creation audit.
    occupied = {existing[pk].line_number for pk in ids} | {item['line_number'] for item in items}
    temporary = 1
    for pk in sorted(changed):
        while temporary in occupied:
            temporary += 1
        record.items.filter(pk=pk).update(line_number=temporary)
        occupied.add(temporary)
    for item in items:
        values = {key: value for key, value in item.items() if key != 'id'}
        if 'id' not in item:
            WarehouseTransferItem.objects.create(transfer=record, create_by=actor_username, modified_by=actor_username, **values)
        elif item['id'] in changed:
            record.items.filter(pk=item['id']).update(**values, modified_by=actor_username, updated_at=timezone.now())
            record_activity(existing[item['id']], 'updated', actor=actor_username)


@transaction.atomic
def create_warehouse_transfer(actor, validated_data, validate_items_fn, validate_header_fn, create_record_fn, load_record_fn):
    lock_warehouse_scope(actor)
    require_transfer_permission(actor, 'add')
    items = validated_data.pop('items')
    validate_items_fn(items)
    record = create_record_fn(validate_header_fn(validated_data))
    for item in items:
        WarehouseTransferItem.objects.create(transfer=record, create_by=record.create_by, modified_by=record.modified_by, **item)
    return load_record_fn(record)


@transaction.atomic
def update_warehouse_transfer(instance, actor, validated_data, set_instance_fn, validate_items_fn, validate_header_fn, update_record_fn, load_record_fn):
    current = lock_transfer(instance.pk, actor)
    set_instance_fn(current)
    items = validated_data.pop('items', None)
    validated_data = validate_header_fn(validated_data)
    if items is not None:
        validate_items_fn(items)
        replace_transfer_lines(current, items, actor.get_username())
    record = update_record_fn(current, validated_data)
    return load_record_fn(record)


@transaction.atomic
def delete_warehouse_transfer(pk, actor):
    current = lock_transfer(pk, actor, 'delete')
    current.items.all().delete()
    current.delete()


def transfer_form_options(scope):
    if not all_warehouse_access(scope):
        raise PermissionDenied('Creating or editing transfers requires access to both warehouses.')
    warehouses = [{'value': row.pk, 'label': str(row)} for row in WareHouse.objects.filter(is_active=True).order_by('name', 'pk')]
    return {
        'source_warehouse': warehouses,
        'destination_warehouse': warehouses,
        'product': [
            {'value': row.pk, 'label': f'{row.sku} — {row.name}', 'unit': row.unit_id,
             'unit_label': f'{row.unit.name} ({row.unit.code})'}
            for row in Product.objects.filter(has_variants=False).select_related('unit').order_by('name', 'pk')
        ],
    }


def complete_transfer(actor, transfer_id):
    require_transfer_permission(actor, 'change')
    try:
        with transaction.atomic(), localcontext() as context:
            context.prec = 50
            scope = lock_warehouse_scope(actor)
            require_transfer_permission(actor, 'change')
            records = transfer_queryset(WarehouseTransfer.objects.prefetch_related('items__product', 'items__unit'), scope, write=True)
            now = timezone.now()
            claimed = records.filter(pk=transfer_id, is_completed=False).update(
                is_completed=True, modified_by=actor.get_username(), updated_at=now)
            try:
                record = records.select_for_update().get(pk=transfer_id)
            except WarehouseTransfer.DoesNotExist as exc:
                raise NotFound('Warehouse transfer not found.') from exc
            if not claimed:
                return record, False
            if record.source_warehouse_id == record.destination_warehouse_id:
                raise ValidationError({'destination_warehouse': 'Choose a different destination warehouse.'})
            warehouses = list(WareHouse.objects.select_for_update().filter(
                pk__in=[record.source_warehouse_id, record.destination_warehouse_id]).order_by('pk'))
            if len(warehouses) != 2 or any(not warehouse.is_active for warehouse in warehouses):
                raise ValidationError({'warehouse': 'Both warehouses must be active before completing a transfer.'})
            items = list(record.items.all())
            if not items:
                raise ValidationError({'items': 'Add at least one product before completing the transfer.'})
            # Stable lock order matches purchases/sales; repeated products share one balance update.
            products = {product.pk: product for product in Product.objects.select_for_update().filter(
                pk__in={item.product_id for item in items}).order_by('pk')}
            quantities = defaultdict(Decimal)
            for item in items:
                product = products.get(item.product_id)
                if product is not None and product.has_variants:
                    raise ValidationError({'items': f'Line {item.line_number}: choose an individual variant to transfer.'})
                if product is None or item.unit_id != product.unit_id:
                    raise ValidationError({'items': f'Line {item.line_number}: use the product unit.'})
                if not item.quantity.is_finite() or item.quantity <= 0:
                    raise ValidationError({'items': 'Every transfer quantity must be positive.'})
                quantities[item.product_id] += item.quantity
            for product_id, quantity in sorted(quantities.items()):
                if quantity > MAX_STOCK_QUANTITY:
                    raise ValidationError({'quantity': 'The combined quantity exceeds the supported stock limit.'})
                balances = {stock.warehouse_id: stock for stock in Stock.objects.select_for_update().filter(
                    warehouse_id__in=[record.source_warehouse_id, record.destination_warehouse_id],
                    product_id=product_id).order_by('warehouse_id', 'pk')}
                source = balances.get(record.source_warehouse_id)
                if source is None or source.quantity < quantity:
                    raise ValidationError({'quantity': f'Insufficient stock for {products[product_id].sku} in the source warehouse.'})
                destination = balances.get(record.destination_warehouse_id)
                if destination is None:
                    destination = Stock.objects.create(
                        warehouse_id=record.destination_warehouse_id, product_id=product_id, quantity=Decimal('0'),
                        create_by=actor.get_username(), modified_by=actor.get_username(),
                    )
                expected_source = source.quantity - quantity
                expected_destination = destination.quantity + quantity
                moved_out = Stock.objects.filter(pk=source.pk, quantity__gte=quantity).update(
                    quantity=F('quantity') - quantity, updated_at=now, modified_by=actor.get_username())
                moved_in = Stock.objects.filter(pk=destination.pk, quantity__lte=MAX_STOCK_QUANTITY - quantity).update(
                    quantity=F('quantity') + quantity, updated_at=now, modified_by=actor.get_username())
                if not moved_out:
                    raise ValidationError({'quantity': 'Insufficient stock in the source warehouse.'})
                if not moved_in:
                    raise ValidationError({'quantity': 'The destination stock would exceed the supported quantity limit.'})
                source.refresh_from_db(fields=['quantity'])
                destination.refresh_from_db(fields=['quantity'])
                if source.quantity != expected_source or destination.quantity != expected_destination:
                    raise ValidationError({'quantity': 'The database cannot store the resulting stock quantities accurately.'})
                record_activity(source, 'stock_changed', actor=actor)
                record_activity(destination, 'stock_changed', actor=actor)
            record_activity(record, 'completed', actor=actor)
            return record, True
    except OperationalError as exc:
        if is_lock_or_deadlock(exc):
            raise TransferBusy() from exc
        raise
    except IntegrityError as exc:
        raise TransferBusy('The transfer could not be completed. Check its stock references and retry.') from exc
    except InvalidOperation as exc:
        raise ValidationError({'quantity': 'The resulting quantity exceeds database precision. Stock was not transferred.'}) from exc
