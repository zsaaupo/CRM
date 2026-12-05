"""Validate sales returns and post stock and refund changes atomically."""

from decimal import Decimal, InvalidOperation, localcontext

from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from accounting.services import post_sales_return_refund, return_refund_amount
from audit_log.services.services import bulk_create_with_audit, record_activities, record_activity
from common.services.returns import lock_editable_return, sum_returned_quantities, validate_stored_return_quantities
from inventory.models import Product
from warehouse.models import WareHouse
from warehouse.scope import lock_warehouse_scope, scoped_queryset
from warehouse.services import restock

from ..models import MONEY_PRECISION, SalesOrder, SalesOrderItemComponent, SalesReturn, SalesReturnItem
from ..permissions import RETURN_WRITE
from .combos import sold_stock
from .instruments import CENT
from .rewards import reverse_rewards


class ReturnCompleted(APIException):
    status_code = 409
    default_detail = 'Completed sales returns are read-only.'
    default_code = 'return_completed'


class ReturnBusy(APIException):
    status_code = 409
    default_detail = 'This return or its stock is being updated. Retry the request. A return can restock only once.'
    default_code = 'return_busy'


def require_return_permissions(user, *permissions):
    if not has_role_permissions(user, permissions):
        raise PermissionDenied('Your role does not have permission for this sales return action.')


def completed_orders(scope):
    return scoped_queryset(SalesOrder.objects.filter(is_completed=True, warehouse__isnull=False), scope)


def scoped_returns(queryset, scope):
    return scoped_queryset(queryset, scope, 'sales_order__warehouse_id')


def lock_return(pk, user, action='change'):
    scope = lock_warehouse_scope(user)
    require_return_permissions(user, f'sale.{action}_salesreturn')
    records = scoped_returns(SalesReturn.objects.all(), scope)
    return lock_editable_return(records, pk, not_found_message='Sales return not found.',
                                completed_error=ReturnCompleted)


def returned_quantities(order, exclude_return=None):
    lines = SalesReturnItem.objects.filter(sales_return__sales_order=order, sales_return__is_completed=True)
    if exclude_return is not None:
        lines = lines.exclude(sales_return_id=exclude_return)
    return sum_returned_quantities(lines.values_list('sales_order_item_id', 'quantity'))


def validate_items(order, quantities, products=None, *, previous=None):
    if not quantities:
        raise ValidationError({'items': 'Add at least one return quantity.'})
    sold = {line.pk: line for line in order.items.select_related('product__product_type')
            .filter(pk__in=quantities).prefetch_related('combo_components')}
    returned = returned_quantities(order) if previous is None else previous
    for pk, quantity in quantities.items():
        line = sold.get(pk)
        if line is None:
            raise ValidationError({'items': 'Choose items from the original sales order.'})
        product = line.product if products is None else products[line.product_id]
        if not product.is_returnable:
            raise ValidationError({'items': f'Line {line.line_number}: {product.name} is marked as non-returnable.'})
        if product.unit_id != line.unit_id:
            raise ValidationError({'items': f'Line {line.line_number}: the original sale unit must match the product unit.'})
        remaining = line.quantity - returned[pk]
        if not quantity.is_finite() or quantity <= 0 or quantity > remaining:
            raise ValidationError({'items': f'Line {line.line_number}: enter a positive quantity up to {max(remaining, 0)}.'})
        if product.product_type.uses_components and quantity != quantity.to_integral_value():
            raise ValidationError({'items': f'Line {line.line_number}: enter a whole number of combos.'})
    return sold


def check_stored_return_quantities(record, expected):
    validate_stored_return_quantities(record.items.values_list('sales_order_item_id', 'quantity'), expected)


@transaction.atomic
def create_sales_return(user, validated_data, validate_fn, create_header_fn):
    scope = lock_warehouse_scope(user)
    require_return_permissions(user, *RETURN_WRITE)
    order = completed_orders(scope).filter(pk=validated_data['sales_order'].pk).first()
    if order is None:
        raise ValidationError({'sales_order': 'Choose a completed sale in your warehouse scope.'})
    validated_data['sales_order'] = order
    values = validate_fn(validated_data)
    items = values.pop('items')
    record = create_header_fn(values)
    bulk_create_with_audit(SalesReturnItem.objects, [
        SalesReturnItem(
            sales_return=record, sales_order_item_id=item['sales_order_item'], quantity=item['quantity'],
            create_by=record.create_by, modified_by=record.modified_by,
        ) for item in items
    ])
    check_stored_return_quantities(record, {item['sales_order_item']: item['quantity'] for item in items})
    return record


@transaction.atomic
def update_sales_return(instance, user, validated_data, set_instance_fn, validate_fn, update_header_fn):
    current = lock_return(instance.pk, user)
    set_instance_fn(current)
    values = validate_fn(validated_data)
    items = values.pop('items', None)
    if items is not None:
        expected = {row['sales_order_item']: row['quantity'] for row in items}
        existing = {row.sales_order_item_id: row for row in current.items.all()}
        added = expected.keys() - existing.keys()
        removed = existing.keys() - expected.keys()
        changed = {key for key in expected.keys() & existing.keys() if expected[key] != existing[key].quantity}
        permissions = tuple(f'sale.{action}_salesreturnitem' for action, rows in (
            ('add', added), ('change', changed), ('delete', removed),
        ) if rows)
        if permissions:
            require_return_permissions(user, *permissions)
        actor = user.get_username()
        if removed:
            current.items.filter(sales_order_item_id__in=removed).delete()
        if added:
            bulk_create_with_audit(SalesReturnItem.objects, [
                SalesReturnItem(sales_return=current, sales_order_item_id=key, quantity=expected[key],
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
            SalesReturnItem.objects.bulk_update(changed_lines, ['quantity', 'modified_by', 'updated_at'])
            record_activities(changed_lines, 'updated', actor=user, using=current._state.db)
        check_stored_return_quantities(current, expected)
    return update_header_fn(current, values)


@transaction.atomic
def delete_sales_return(pk, user):
    current = lock_return(pk, user, 'delete')
    if current.items.exists():
        require_return_permissions(user, 'sale.delete_salesreturnitem')
        current.items.all().delete()
    current.delete()


def return_order_option(order):
    label = f'{order.order_number} ({order.order_date})'
    if order.customer_id:
        label = f'{label} · {order.customer.name}'
    return {'value': order.pk, 'label': label, 'warehouse': order.warehouse.name, 'order_date': order.order_date}


def sales_return_options(scope, queryset, *, pk=None, order_id=None):
    orders = completed_orders(scope).select_related('warehouse', 'customer')
    if pk is not None:
        record = get_object_or_404(scoped_returns(queryset, scope), pk=pk)
        order = record.sales_order
    elif order_id is not None:
        order = get_object_or_404(orders.filter(warehouse__is_active=True), pk=order_id)
    else:
        return {'orders': [return_order_option(row) for row in orders.filter(warehouse__is_active=True)]}

    returned = returned_quantities(order)
    lines = []
    for line in order.items.select_related('product', 'unit'):
        remaining = max(line.quantity - returned[line.pk], Decimal('0'))
        lines.append({
            'id': line.pk, 'line_number': line.line_number, 'product_name': line.product.name,
            'product_sku': line.product.sku, 'unit_code': line.unit.code, 'sold_quantity': str(line.quantity),
            'returned_quantity': str(returned[line.pk]), 'remaining_quantity': str(remaining),
            'returnable': order.warehouse.is_active and line.product.is_returnable and line.product.unit_id == line.unit_id,
        })
    return {'order': return_order_option(order), 'lines': lines}


def complete_return(user, pk):
    from common.services.payment_checkout import require_confirmed_gateway_refund

    require_return_permissions(user, 'sale.change_salesreturn')
    try:
        with transaction.atomic(), localcontext() as context:
            context.prec = 50
            scope = lock_warehouse_scope(user)
            require_return_permissions(user, 'sale.change_salesreturn')
            records = scoped_returns(SalesReturn.objects.all(), scope)
            now = timezone.now()
            claimed = records.filter(pk=pk, is_completed=False).update(
                is_completed=True, completed_at=now, modified_by=user.get_username(), updated_at=now,
            )
            record = records.select_for_update().filter(pk=pk).first()
            if record is None:
                raise NotFound('Sales return not found.')
            if not claimed:
                return record, False

            # Serialize competing returns against the same completed sale before totaling returned quantities.
            orders = completed_orders(scope).filter(pk=record.sales_order_id)
            if not orders.update(is_completed=F('is_completed')):
                raise ValidationError({'sales_order': 'A completed sale with a warehouse is required.'})
            order = orders.get()
            record.sales_order = order
            warehouse = WareHouse.objects.select_for_update().filter(pk=order.warehouse_id, is_active=True).first()
            if warehouse is None:
                raise ValidationError({'warehouse': 'The original sale warehouse must be active.'})
            if record.return_date < order.order_date:
                raise ValidationError({'return_date': 'The return date cannot be before the sales order date.'})
            quantities = dict(record.items.values_list('sales_order_item_id', 'quantity'))
            product_ids = set(order.items.filter(pk__in=quantities).values_list('product_id', flat=True))
            product_ids.update(SalesOrderItemComponent.objects.filter(sale_item_id__in=quantities,
                               sale_item__sales_order=order).values_list('product_id', flat=True))
            products = {product.pk: product for product in Product.objects.select_related('product_type')
                        .select_for_update(of=('self',)).filter(pk__in=product_ids).order_by('pk')}
            previous = returned_quantities(order, exclude_return=pk)
            sold = validate_items(order, quantities, products=products, previous=previous)
            stock_quantities = sum_returned_quantities(
                stock for line_id, quantity in quantities.items() for stock in sold_stock(sold[line_id], quantity, products)
            )
            refund_amount = return_refund_amount(order, quantities, previous)
            require_confirmed_gateway_refund(record, refund_amount)
            from tax_management.services.posting import post_return

            post_return(record, order, quantities, previous, user, date=record.return_date, source='sale',
                        precision=CENT if hasattr(order, 'pos_ticket') else MONEY_PRECISION)
            restock(warehouse, stock_quantities, user, now)
            post_sales_return_refund(record, scope, user, date=timezone.localdate(now), amount=refund_amount)
            reverse_rewards(record, order, quantities, previous)
            record_activity(record, 'completed', actor=user)
            return record, True
    except OperationalError as exc:
        if 'locked' in str(exc).lower() or 'deadlock' in str(exc).lower():
            raise ReturnBusy() from exc
        raise
    except IntegrityError as exc:
        raise ReturnBusy() from exc
    except InvalidOperation as exc:
        raise ValidationError({'quantity': 'The resulting quantity exceeds database precision.'}) from exc
