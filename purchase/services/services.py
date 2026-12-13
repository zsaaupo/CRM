"""Purchase domain validation, totals, option builders, receiving, and return helpers."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from accounting.services import available_payment_accounts, payment_account_error, payment_account_options, post_received_purchase_payment
from audit_log.services.services import record_activity
from common.calculations import calculate_line_amounts, calculate_order_totals
from common.models import TradeStatus
from inventory.models import Currency, Product
from people.models import Party
from warehouse.models import Stock, WareHouse
from warehouse.scope import lock_warehouse_scope, scoped_queryset, warehouse_scope, warehouse_scope_options

from ..models import MONEY_PRECISION, PurchaseOrder, PurchaseOrderItem, PurchaseReturn
from .returns import lock_return, received_orders, require_permissions, returned_quantities, scoped_returns


MAX_STOCK_QUANTITY = Decimal('999999999999.99')


class PurchaseReceived(APIException):
    status_code = 409
    default_detail = 'Received purchases and their items are read-only and cannot be changed or deleted.'
    default_code = 'purchase_received'


class PurchaseBusy(APIException):
    status_code = 409
    default_detail = 'This purchase or stock is being updated. Retry the request; receiving the same purchase does not add stock twice.'
    default_code = 'purchase_busy'


def validate_purchase_order(order):
    """Validate supplier eligibility, base-currency exchange rate, and payment account."""
    errors = {}
    if order.supplier_id:
        party_model = order._meta.get_field('supplier').related_model
        eligible = party_model.objects.filter(pk=order.supplier_id, is_supplier=True).exists()
        # Keep an existing historical link usable when only other order fields change.
        unchanged = not eligible and order.pk is not None and PurchaseOrder.objects.filter(
            pk=order.pk, supplier_id=order.supplier_id,
        ).exists()
        if not eligible and not unchanged:
            errors['supplier'] = 'Choose a non-deleted party marked as a supplier.'
    if order.currency_id == settings.INVENTORY_BASE_CURRENCY and order.exchange_rate != Decimal('1'):
        errors['exchange_rate'] = 'The base currency exchange rate must be 1.'
    if order.payment_account_id:
        error = payment_account_error(order.payment_account, order.warehouse_id)
        if error:
            errors['payment_account'] = error
    if errors:
        raise ModelValidationError(errors)


def calculate_purchase_order_totals(order):
    """Compute (subtotal, tax_total, grand_total) across purchase items and shipping."""
    return calculate_order_totals(order)


def validate_purchase_order_item(item):
    """Ensure the order line unit matches the product's base unit."""
    if item.product_id and item.unit_id:
        try:
            product = item.product
        except item._meta.get_field('product').related_model.DoesNotExist:
            return  # Foreign-key validation reports a missing product.
        if not product.can_transact:
            raise ModelValidationError({'product': 'Choose an individual, current product SKU.'})
        if product.product_type.uses_components:
            raise ModelValidationError({'product': 'Purchase the individual components of a combo.'})
        if item.unit_id != product.unit_id:
            raise ModelValidationError({'unit': 'Use the product unit. Unit conversion is not supported yet.'})


def calculate_purchase_order_item_amounts(item):
    """Compute (net_amount, tax_amount, line_total) rounded to money precision."""
    net, tax, total = calculate_line_amounts(item, precision=MONEY_PRECISION)
    if item.rounding_adjustment:
        return net + item.rounding_adjustment, tax, total + item.rounding_adjustment
    return net, tax, total


def validate_purchase_return(record):
    """Ensure the source purchase is received with a warehouse and return_date >= order_date."""
    order = PurchaseOrder.objects.filter(pk=record.purchase_order_id).first()
    if order is None:
        return
    if not order.is_received or order.warehouse_id is None:
        raise ModelValidationError({'purchase_order': 'Choose a received purchase with a receiving warehouse.'})
    if record.return_date and record.return_date < order.order_date:
        raise ModelValidationError({'return_date': 'The return date cannot be before the purchase order date.'})


def validate_purchase_return_item(item):
    """Ensure each return item references a line from the same purchase order."""
    if item.purchase_return_id and item.purchase_order_item_id:
        order_item = PurchaseOrderItem.objects.filter(pk=item.purchase_order_item_id).first()
        record = PurchaseReturn.objects.filter(pk=item.purchase_return_id).first()
        if order_item and record and order_item.purchase_order_id != record.purchase_order_id:
            raise ModelValidationError({'purchase_order_item': 'Choose an item from the original purchase order.'})


def purchase_form_options(user, scope, *, include_products=True):
    """Build reference dropdown options for purchase order creation, editing, and CSV import."""
    options = {
        'base_currency': settings.INVENTORY_BASE_CURRENCY,
        'warehouse_scope': warehouse_scope_options(user),
        'supplier': [
            {'value': row.pk, 'label': f'{row.name} ({row.code})'}
            for row in Party.objects.filter(is_supplier=True).order_by('name', 'pk')
        ],
        'warehouse': [
            {'value': row.pk, 'label': str(row)}
            for row in scoped_queryset(WareHouse.objects.filter(is_active=True), warehouse_scope(user), 'pk').order_by('name', 'pk')
        ],
        'payment_account': payment_account_options(available_payment_accounts(scope)),
        'currency': [
            {'value': row.code, 'label': f'{row.name} ({row.code})',
             'exchange_rate': str(row.exchange_rate) if row.exchange_rate is not None else None}
            for row in Currency.objects.order_by('name', 'pk')
        ],
        'status': [
            {'value': row.code, 'label': row.name}
            for row in TradeStatus.objects.order_by('name', 'pk')
        ],
    }
    if include_products:
        options['product'] = [
            {'value': row.pk, 'label': f'{row.sku} — {row.name}', 'unit': row.unit_id,
             'unit_label': f'{row.unit.name} ({row.unit.code})', 'cost_price': str(row.cost_price)}
            for row in Product.objects.stock_products().transaction_products().select_related('unit').order_by('name', 'pk')
        ]
    return options


def _return_order_option(order):
    label = f'{order.order_number} ({order.order_date})'
    if order.supplier_id:
        label = f'{label} · {order.supplier.name}'
    return {'value': order.pk, 'label': label, 'warehouse': order.warehouse.name, 'order_date': order.order_date}


def purchase_return_options(scope, queryset, *, pk=None, purchase_order_param=None):
    """Build eligible received orders or returnable line breakdowns for purchase return forms."""
    orders = received_orders(scope).select_related('warehouse', 'supplier')
    if pk is not None:
        record = get_object_or_404(scoped_returns(queryset, scope), pk=pk)
        order = record.purchase_order
    elif purchase_order_param is not None:
        field = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
        try:
            order_id = field.run_validation(purchase_order_param)
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({'purchase_order': exc.detail}) from exc
        order = get_object_or_404(orders.filter(warehouse__is_active=True), pk=order_id)
    else:
        return {'orders': [_return_order_option(row) for row in orders.filter(warehouse__is_active=True)]}

    returned = returned_quantities(order)
    lines = []
    for line in order.items.select_related('product', 'unit'):
        remaining = max(line.quantity - returned[line.pk], Decimal('0'))
        lines.append({
            'id': line.pk, 'line_number': line.line_number, 'product_name': line.product.name,
            'product_sku': line.product.sku, 'unit_code': line.unit.code, 'received_quantity': str(line.quantity),
            'returned_quantity': str(returned[line.pk]), 'remaining_quantity': str(remaining),
            'returnable': order.warehouse.is_active and line.product.is_returnable and line.product.unit_id == line.unit_id,
        })
    return {'order': _return_order_option(order), 'lines': lines}


@transaction.atomic
def delete_purchase_return(pk, user):
    """Lock a draft purchase return, enforce item delete permissions, and delete it."""
    current = lock_return(pk, user, 'delete')
    if current.items.exists():
        require_permissions(user, 'purchase.delete_purchasereturnitem')
        current.items.all().delete()
    current.delete()


def lock_editable_purchase(pk, actor):
    """Call inside atomic. A conditional write also serializes SQLite writers."""
    try:
        scope = lock_warehouse_scope(actor)
        orders = scoped_queryset(PurchaseOrder.objects.all(), scope)
        orders.filter(pk=pk, is_received=False).update(is_received=False)
        order = orders.select_for_update().get(pk=pk)
    except PurchaseOrder.DoesNotExist as exc:
        raise NotFound('Purchase order not found.') from exc
    except OperationalError as exc:
        if 'locked' in str(exc).lower() or 'deadlock' in str(exc).lower():
            raise PurchaseBusy() from exc
        raise
    if order.is_received:
        raise PurchaseReceived()
    return order


class PurchaseDeleteGuardMixin:
    @transaction.atomic
    def perform_destroy(self, instance):
        if isinstance(instance, PurchaseOrder):
            instance = lock_editable_purchase(instance.pk, self.request.user)
            if instance.items.exists():
                if not has_role_permissions(self.request.user, ('purchase.delete_purchaseorderitem',)):
                    raise PermissionDenied('You do not have permission to delete purchase order items.')
                instance.items.all().delete()
        else:
            lock_editable_purchase(instance.purchase_order_id, self.request.user)
            current = type(instance).objects.filter(pk=instance.pk).first()
            if current is None:
                raise NotFound('Purchase order item not found.')
            if current.purchase_order_id != instance.purchase_order_id:
                raise PurchaseBusy()
            instance = current
        return super().perform_destroy(instance)


def receive_purchase(actor, purchase_id):
    from tax_management.services.posting import post_order

    if not has_role_permissions(actor, ('purchase.change_purchaseorder',)):
        raise PermissionDenied('You do not have permission to receive a purchase.')
    try:
        with transaction.atomic():
            scope = lock_warehouse_scope(actor)
            if not has_role_permissions(actor, ('purchase.change_purchaseorder',)):
                raise PermissionDenied('Your role does not have permission to receive a purchase.')
            orders = scoped_queryset(PurchaseOrder.objects.all(), scope)
            now = timezone.now()
            # This is both a once-only claim and the first database write. Losing
            # requests wait/retry and then see True; any later failure rolls it back.
            claimed = orders.filter(pk=purchase_id, is_received=False).update(
                is_received=True, modified_by=actor.get_username(), updated_at=now)
            try:
                order = orders.select_for_update().get(pk=purchase_id)
            except PurchaseOrder.DoesNotExist as exc:
                raise NotFound('Purchase order not found.') from exc
            if not claimed:
                return order, False
            if not order.warehouse_id:
                raise ValidationError({'warehouse': 'Set the receiving warehouse on this purchase before receiving it.'})
            warehouse = WareHouse.objects.select_for_update().filter(pk=order.warehouse_id).first()
            if warehouse is None or not warehouse.is_active:
                raise ValidationError({'warehouse': 'Choose an active receiving warehouse.'})
            items = list(order.items.order_by('line_number', 'pk'))
            if not items:
                raise ValidationError({'items': 'Add at least one purchase item before receiving.'})
            products = {product.pk: product for product in Product.objects.stock_products().transaction_products().select_for_update().filter(
                pk__in={item.product_id for item in items}).order_by('pk')}
            quantities = defaultdict(Decimal)
            for item in items:
                product = products.get(item.product_id)
                if product is None or item.unit_id != product.unit_id:
                    raise ValidationError({'items': f'Line {item.line_number}: the purchase unit must match the product unit.'})
                if item.quantity <= 0:
                    raise ValidationError({'items': 'Purchase quantities must be positive.'})
                quantities[item.product_id] += item.quantity
            for product_id, quantity in sorted(quantities.items()):
                if quantity > MAX_STOCK_QUANTITY:
                    raise ValidationError({'quantity': 'The received quantity exceeds the supported stock limit.'})
                stock, _ = Stock.objects.get_or_create(warehouse=warehouse, product_id=product_id,
                    defaults={'quantity': Decimal('0'), 'create_by': actor.get_username(),
                              'modified_by': actor.get_username()})
                expected_quantity = stock.quantity + quantity
                updated = Stock.objects.filter(pk=stock.pk, quantity__lte=MAX_STOCK_QUANTITY - quantity).update(
                    quantity=F('quantity') + quantity, updated_at=now, modified_by=actor.get_username())
                if not updated:
                    raise ValidationError({'quantity': 'Receiving this purchase would exceed the stock quantity limit.'})
                stock.refresh_from_db(fields=['quantity'])
                if stock.quantity != expected_quantity:
                    raise ValidationError({'quantity': 'The database cannot store this resulting stock quantity accurately.'})
                record_activity(stock, 'stock_changed', actor=actor)
            document = post_order(order, items, actor, date=timezone.localdate(now), source='purchase')
            invoice = order.supplier_tax_invoice if document else None
            withheld = invoice.vds + invoice.tds if invoice else Decimal('0')
            post_received_purchase_payment(order, scope, actor, date=timezone.localdate(now), withheld=withheld)
            record_activity(order, 'received', actor=actor)
            return order, True
    except OperationalError as exc:
        if 'locked' in str(exc).lower() or 'deadlock' in str(exc).lower():
            raise PurchaseBusy() from exc
        raise
    except IntegrityError as exc:
        raise PurchaseBusy('The purchase could not be received. Check the stock references and retry.') from exc
    except InvalidOperation as exc:
        raise ValidationError({'quantity': 'The stock quantity exceeds the database precision. The purchase was not received.'}) from exc
