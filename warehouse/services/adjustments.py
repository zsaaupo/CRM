from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from audit_log.services.services import record_activity
from inventory.models import Product

from ..models import Stock, StockAdjustment, StockAdjustmentItem, StockCount, WareHouse
from ..scope import is_lock_or_deadlock, lock_warehouse_scope, scoped_queryset
from .services import MAX_STOCK_QUANTITY
from .stock_counts import validate_count_adjustment


class AdjustmentCompleted(APIException):
    status_code = 409
    default_detail = 'Completed adjustments are read-only.'
    default_code = 'adjustment_completed'


class AdjustmentBusy(APIException):
    status_code = 409
    default_detail = 'This adjustment or its stock is being updated. Please retry.'
    default_code = 'adjustment_busy'


def lock_editable_adjustment(adjustment_id, scope):
    """Call within the draft write transaction, after locking warehouse scope."""
    records = scoped_queryset(StockAdjustment.objects.filter(pk=adjustment_id), scope)
    # Make an initial write to serialize competing draft writes and completion on SQLite too.
    records.filter(is_completed=False).update(is_completed=False)
    record = records.select_for_update().first()
    if record is None:
        raise NotFound('Stock adjustment not found.')
    if record.is_completed:
        raise AdjustmentCompleted()
    return record


def adjustment_changes(items):
    product_ids = {item.product_id for item in items}
    products = {product.pk: product for product in Product.objects.stock_products().select_for_update().filter(
        pk__in=product_ids,
    ).order_by('pk')}
    changes = defaultdict(Decimal)
    for item in items:
        product = products.get(item.product_id)
        if product is None:
            raise ValidationError({'items': 'Adjust the stock of the individual combo components.'})
        if item.unit_id != product.unit_id:
            raise ValidationError({'items': f'The unit for {product.sku} changed. Save the draft with the current product unit.'})
        if not item.quantity.is_finite() or item.quantity <= 0:
            raise ValidationError({'items': f'Enter a positive quantity for {product.sku}.'})
        changes[product.pk] += item.quantity if item.operation == StockAdjustmentItem.Operation.ADD else -item.quantity
    return products, changes


def apply_stock_change(warehouse, product, change, username, now):
    stock = Stock.objects.select_for_update().filter(warehouse=warehouse, product=product).first()
    if change < 0 and (stock is None or stock.quantity < -change):
        raise ValidationError({'quantity': f'Insufficient stock for {product.sku} in {warehouse.name}.'})
    expected = (stock.quantity if stock else Decimal('0')) + change
    if expected > MAX_STOCK_QUANTITY:
        raise ValidationError({'quantity': f'The resulting stock for {product.sku} exceeds the quantity limit.'})
    if stock is None:
        stock = Stock.objects.create(warehouse=warehouse, product=product, quantity=expected,
                                     create_by=username, modified_by=username)
    else:
        Stock.objects.filter(pk=stock.pk).update(quantity=expected, updated_at=now, modified_by=username)
        record_activity(stock, 'stock_changed', actor=username)
    stock.refresh_from_db(fields=['quantity'])
    if stock.quantity != expected:
        raise ValidationError({'quantity': f'The database cannot store the resulting stock for {product.sku} accurately.'})


def save_adjustment_items(record, items, username):
    existing = {item.pk: item for item in record.items.all()}
    retained = {item['id'] for item in items if 'id' in item}
    if not retained.issubset(existing):
        raise ValidationError({'items': 'Every line ID must belong to this adjustment.'})
    record.items.filter(pk__in=existing.keys() - retained).delete()
    occupied = {item.line_number for item in existing.values()}
    temporary_number = len(items)
    # Stage moved lines before assigning their final positions so swaps keep their IDs and audit history.
    for number, item in enumerate(items, start=1):
        line = existing.get(item.get('id'))
        if line and line.line_number != number:
            temporary_number += 1
            while temporary_number in occupied:
                temporary_number += 1
            record.items.filter(pk=line.pk).update(line_number=temporary_number)
    for number, item in enumerate(items, start=1):
        product = item['product']
        values = {'line_number': number, 'product_id': product.pk, 'unit_id': product.unit_id,
                  'operation': item['operation'], 'quantity': item['quantity']}
        line = existing.get(item.get('id'))
        if line is None:
            record.items.create(**values, create_by=username, modified_by=username)
        elif any(getattr(line, name) != value for name, value in values.items()):
            for name, value in values.items():
                setattr(line, name, value)
            line.modified_by = username
            line.save(update_fields=[*values, 'modified_by', 'updated_at'])


def saved_adjustment_record(record_queryset, record_pk, items):
    message = 'The database cannot store one or more adjustment quantities accurately.'
    try:
        saved = record_queryset.get(pk=record_pk)
    except InvalidOperation as exc:
        raise ValidationError({'items': message}) from exc
    if items is not None and any(line.quantity != item['quantity'] for line, item in zip(saved.items.all(), items, strict=True)):
        raise ValidationError({'items': message})
    return saved


@transaction.atomic
def delete_stock_adjustment(pk, actor, check_permissions_fn):
    scope = lock_warehouse_scope(actor)
    check_permissions_fn()
    adjustment = lock_editable_adjustment(pk, scope)
    linked = StockCount.objects.filter(adjustment=adjustment)
    count = linked.first()
    if count:
        linked.update(adjustment=None, modified_by=actor.get_username(), updated_at=timezone.now())
        record_activity(count, 'adjustment_discarded', actor=actor)
    adjustment.delete()


def adjustment_form_options(scope):
    warehouses = scoped_queryset(WareHouse.objects.filter(is_active=True), scope, 'pk')
    products = Product.objects.stock_products().select_related('unit').order_by('name', 'pk')
    return {
        'warehouse': [{'value': row.pk, 'label': str(row)} for row in warehouses.order_by('name', 'pk')],
        'product': [{'value': row.pk, 'label': str(row), 'unit_label': str(row.unit)} for row in products],
    }


def complete_adjustment(actor, adjustment_id):
    permission = ('warehouse.change_stockadjustment',)
    if not has_role_permissions(actor, permission):
        raise PermissionDenied('Your role does not have permission to complete stock adjustments.')
    try:
        with transaction.atomic(), localcontext() as context:
            context.prec = 50
            scope = lock_warehouse_scope(actor)
            if not has_role_permissions(actor, permission):
                raise PermissionDenied('Your role does not have permission to complete stock adjustments.')
            records = scoped_queryset(StockAdjustment.objects.filter(pk=adjustment_id), scope)
            now = timezone.now()
            username = actor.get_username()
            claimed = records.filter(is_completed=False).update(
                is_completed=True, completed_at=now, modified_by=username, updated_at=now,
            )
            record = records.select_for_update().first()
            if record is None:
                raise NotFound('Stock adjustment not found.')
            if not claimed:
                return record, False
            warehouse = WareHouse.objects.select_for_update().filter(pk=record.warehouse_id, is_active=True).first()
            if warehouse is None:
                raise ValidationError({'warehouse': 'Choose an active warehouse.'})
            items = list(record.items.all())
            if not items:
                raise ValidationError({'items': 'Add at least one product before completing the adjustment.'})
            products, changes = adjustment_changes(items)
            validate_count_adjustment(record, changes)
            for product_id, change in sorted(changes.items()):
                if change:
                    apply_stock_change(warehouse, products[product_id], change, username, now)
            record_activity(record, 'completed', actor=actor)
            return record, True
    except OperationalError as exc:
        if is_lock_or_deadlock(exc):
            raise AdjustmentBusy() from exc
        raise
    except IntegrityError as exc:
        raise AdjustmentBusy() from exc
    except InvalidOperation as exc:
        raise ValidationError({'quantity': 'The resulting stock exceeds the database precision.'}) from exc
