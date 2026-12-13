from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from accounting.models import base_currency
from accounting.services import available_payment_accounts, lock_payment_account, payment_account_options, post_completed_sale_payment
from audit_log.services.services import bulk_create_with_audit, record_activity
from common.concurrency import is_lock_or_deadlock
from common.models import TradeStatus
from inventory.models import Currency, Product
from inventory.services.order_csv import order_csv_template
from people.models import Party
from report.services import document_context
from warehouse.models import WareHouse
from warehouse.scope import lock_warehouse_scope, scoped_queryset, warehouse_scope, warehouse_scope_options
from warehouse.services import deduct_stock

from ..models import Chalan, PackingSlip, SalesOrder, SalesOrderItem, SalesQuotation, SalesQuotationItem, quotation_valid_until
from ..permissions import ACTION_PERMISSIONS, QUOTE_ADD
from .combos import sold_stock
from .promotions import reprice_order_discounts
from .rewards import award_rewards


CHALAN_PRICE_FIELDS = ('unit_price', 'discount_amount', 'tax_rate')
LINE_FIELDS = ('line_number', 'product_id', 'description', 'unit_id', 'quantity', 'unit_price', 'discount_amount', 'tax_rate')
SALES_FIELDS = ('customer_id', 'warehouse_id', 'currency_id', 'exchange_rate', 'customer_reference',
                'billing_address', 'shipping_address', 'shipping_cost')
Status = SalesQuotation.Status


class SaleCompleted(APIException):
    status_code = 409
    default_detail = 'Completed sales and their items are read-only and cannot be changed or deleted.'
    default_code = 'sale_completed'


class ChalanDelivered(APIException):
    status_code = 409
    default_detail = 'Delivered Chalans are read-only.'
    default_code = 'chalan_delivered'


class ChalanStockInTransit(APIException):
    status_code = 409
    default_detail = 'Record the return before deleting a Chalan with stock still with the courier.'
    default_code = 'chalan_stock_in_transit'


class SaleBusy(APIException):
    status_code = 409
    default_detail = 'This sale or stock is being updated. Retry the request; completing the same sale does not deduct stock twice.'
    default_code = 'sale_busy'


class QuotationConflict(APIException):
    status_code = 409
    default_detail = 'This action is unavailable for the current quotation status.'
    default_code = 'quotation_conflict'


class QuotationBusy(APIException):
    status_code = 409
    default_detail = 'This quotation is being updated. Retry the request.'
    default_code = 'quotation_busy'


def sales_currency_options():
    return [
        {'value': row.code, 'label': f'{row.name} ({row.code})',
         'exchange_rate': str(row.exchange_rate) if row.exchange_rate is not None else None}
        for row in Currency.objects.order_by('name', 'pk')
    ]


def sales_product_options(*, include_unit_name=True):
    return [
        {'value': row.pk, 'label': f'{row.sku} — {row.name}', 'unit': row.unit_id,
         'unit_label': f'{row.unit.name} ({row.unit.code})' if include_unit_name else row.unit.code,
         'currency': row.currency_id, 'sale_price': str(row.sale_price),
         'minimum_sale_price': str(row.minimum_sale_price) if row.minimum_sale_price is not None else None,
         'tax_rate': str(row.product_tax)}
        for row in Product.objects.regular_products().stock_products().transaction_products()
        .select_related('unit').order_by('name', 'pk')
    ]


def sale_csv_template():
    return order_csv_template('sale-import-template.csv')


def sales_form_options(user, scope, *, customer_queryset, include_products=True, include_payment_accounts=True):
    options = {
        'base_currency': settings.INVENTORY_BASE_CURRENCY,
        'warehouse_scope': warehouse_scope_options(user),
        'customer': [
            {'value': row.pk, 'label': f'{row.name} ({row.code})', 'address': row.address}
            for row in customer_queryset.order_by('name', 'pk')
        ],
        'warehouse': [
            {'value': row.pk, 'label': row.name}
            for row in scoped_queryset(WareHouse.objects.filter(is_active=True), warehouse_scope(user), 'pk').order_by('name', 'pk')
        ],
        'currency': sales_currency_options(),
        'status': [
            {'value': row.code, 'label': row.name}
            for row in TradeStatus.objects.order_by('name', 'pk')
        ],
    }
    if include_products:
        options['product'] = sales_product_options()
    if include_payment_accounts:
        options['payment_account'] = payment_account_options(available_payment_accounts(scope))
    return options


def chalan_form_options(user, scope):
    warehouses = scoped_queryset(WareHouse.objects.filter(is_active=True), scope, 'pk')
    return {
        'base_currency': base_currency(),
        'currency': sales_currency_options(),
        'warehouse_scope': warehouse_scope_options(user),
        'warehouse': [{'value': warehouse.pk, 'label': warehouse.name}
                      for warehouse in warehouses.order_by('name', 'pk')],
        'customer': [
            {'value': customer.pk, 'label': f'{customer.name} ({customer.code})', 'address': customer.address,
             'recipient_name': customer.contact_person, 'recipient_phone': customer.phone}
            for customer in Party.objects.filter(is_customer=True).order_by('name', 'pk')
        ],
        'product': sales_product_options(include_unit_name=False),
    }


def lock_order(pk, actor):
    """Call inside atomic. Serialize order/line edits with completion, including on SQLite."""
    try:
        scope = lock_warehouse_scope(actor)
        orders = scoped_queryset(SalesOrder.objects.all(), scope)
        orders.filter(pk=pk, is_completed=False).update(is_completed=False)
        order = orders.select_for_update().get(pk=pk)
    except SalesOrder.DoesNotExist as exc:
        raise NotFound('Sales order not found.') from exc
    if order.is_completed:
        raise SaleCompleted()
    return order


def lock_chalan(scope, **lookup):
    """Lock the Chalan before changing its items or linked workflow records."""
    records = scoped_queryset(Chalan.objects.all(), scope).filter(**lookup)
    records.update(updated_at=F('updated_at'))
    return get_object_or_404(records.select_for_update())


def require_editable_chalan(chalan):
    if chalan.is_delivered:
        raise ChalanDelivered()


@transaction.atomic
def delete_chalan(pk, actor):
    scope = lock_warehouse_scope(actor)
    if not has_role_permissions(actor, ('sale.delete_chalan',)):
        raise PermissionDenied('Your role does not have permission to delete Chalans.')
    chalan = lock_chalan(scope, pk=pk)
    require_editable_chalan(chalan)
    if chalan.stock_in_transit:
        raise ChalanStockInTransit()
    if chalan.items.exists() and not has_role_permissions(actor, ('sale.delete_chalanitem',)):
        raise PermissionDenied('Your role does not have permission to delete Chalan items.')

    delivery = getattr(chalan, 'delivery', None)
    if delivery:
        delivery.status_updates.all().delete()
        delivery.delete()
    PackingSlip.objects.filter(chalan=chalan).delete()
    chalan.items.all().delete()
    chalan.delete()


def require_item_permission(request, action):
    if request is not None and not has_role_permissions(request.user, (f'sale.{action}_salesorderitem',)):
        raise PermissionDenied(f'You do not have permission to {action} sales order items.')


def replace_sales_lines(document, items, actor, require_permission):
    """Replace nested lines while retaining IDs and audit history for existing lines."""
    relation = document._meta.get_field('items')
    existing = {item.pk: item for item in document.items.all()}
    ids = [item['id'] for item in items if 'id' in item]
    if len(set(ids)) != len(ids) or any(pk not in existing for pk in ids):
        raise ValidationError({
            'items': [f'Item IDs must be unique and belong to this {document._meta.verbose_name}.'],
        })
    removed = set(existing) - set(ids)
    if removed:
        require_permission('delete')
    if any('id' not in item for item in items):
        require_permission('add')
    changed = set()
    for item in items:
        if 'id' not in item:
            continue
        original = existing[item['id']]
        if any(getattr(original, key + '_id' if key in ('product', 'unit') else key) !=
               (value.pk if key in ('product', 'unit') else value)
               for key, value in item.items() if key != 'id'):
            changed.add(item['id'])
    if changed:
        require_permission('change')
    document.items.filter(pk__in=removed).delete()
    # Free final line numbers first so swaps retain IDs and creation history.
    occupied = {existing[pk].line_number for pk in ids} | {item['line_number'] for item in items}
    temporary = 1
    for pk in sorted(changed):
        while temporary in occupied:
            temporary += 1
        document.items.filter(pk=pk).update(line_number=temporary)
        occupied.add(temporary)
    now = timezone.now()
    for item in items:
        values = {key: value for key, value in item.items() if key != 'id'}
        if 'id' not in item:
            relation.related_model.objects.create(
                **{relation.field.name: document}, create_by=actor, modified_by=actor, **values)
        elif item['id'] in changed:
            document.items.filter(pk=item['id']).update(**values, modified_by=actor, updated_at=now)
            record_activity(existing[item['id']], 'updated', actor=actor)


def save_chalan_items(chalan, items, user, actor):
    def require_permission(action):
        if not has_role_permissions(user, (f'sale.{action}_chalanitem',)):
            raise PermissionDenied(f'You do not have permission to {action} Chalan items.')

    previous = {
        pk: amounts for pk, *amounts in chalan.items.values_list('pk', *CHALAN_PRICE_FIELDS)
    }
    expected = {}
    errors = []
    for item in items:
        stored = previous.get(item.get('id'), (Decimal('0'),) * len(CHALAN_PRICE_FIELDS))
        price, discount, rate = (item.get(field, value) for field, value in zip(CHALAN_PRICE_FIELDS, stored))
        quantity = item['quantity']
        expected[item['line_number']] = (quantity, price, discount, rate)
        with localcontext() as context:
            context.prec = 50
            errors.append({'discount_amount': ['Discount cannot exceed quantity times unit price.']}
                          if discount > quantity * price else {})
    if any(errors):
        raise ValidationError({'items': errors})

    replace_sales_lines(chalan, items, actor, require_permission)
    actual = {
        number: (quantity, price, discount, rate)
        for number, quantity, price, discount, rate in chalan.items.values_list(
            'line_number', 'quantity', *CHALAN_PRICE_FIELDS,
        )
    }
    if actual != expected:
        raise ValidationError({'items': 'The database could not store the quantities or amounts exactly.'})


def validate_dispatched_stock(chalan, values, items):
    if 'warehouse' in values and values['warehouse'].pk != chalan.warehouse_id:
        raise ValidationError({'warehouse': 'The warehouse is locked while stock is with the courier.'})
    if items is not None:
        dispatched = {pk: (product, unit, quantity) for pk, product, unit, quantity in chalan.items.values_list(
            'pk', 'product_id', 'unit_id', 'quantity',
        )}
        submitted = {item.get('id'): (item['product'].pk, item['unit'].pk, item['quantity']) for item in items}
        if dispatched != submitted:
            raise ValidationError({'items': 'Products and quantities are locked while stock is with the courier.'})


@transaction.atomic
def generate_packing_slip(scope, actor_username, pk):
    chalan = lock_chalan(scope, pk=pk)
    if not chalan.items.exists():
        raise ValidationError({'detail': 'Add at least one item to the Chalan before generating a packing slip.'})
    return PackingSlip.objects.get_or_create(chalan=chalan, defaults={'create_by': actor_username, 'modified_by': actor_username})


@transaction.atomic
def delete_order(order, request):
    order = lock_order(order.pk, request.user)
    if not has_role_permissions(request.user, ('sale.delete_salesorder',)):
        raise PermissionDenied('Your role does not have permission to delete sales orders.')
    if order.items.exists():
        require_item_permission(request, 'delete')
        order.items.all().delete()
    order.delete()


def complete_sale(actor, sale_id, *, settle=None):
    from tax_management.services.posting import post_order

    if not has_role_permissions(actor, ('sale.change_salesorder',)):
        raise PermissionDenied('You do not have permission to complete a sale.')
    try:
        with transaction.atomic():
            scope = lock_warehouse_scope(actor)
            if not has_role_permissions(actor, ('sale.change_salesorder',)):
                raise PermissionDenied('You do not have permission to complete a sale.')
            orders = scoped_queryset(SalesOrder.objects.all(), scope)
            now = timezone.now()
            # Claim once as the first write; errors roll back both the flag and stock.
            claimed = orders.filter(pk=sale_id, is_completed=False).update(
                is_completed=True, fulfilled_at=now, modified_by=actor.get_username(), updated_at=now)
            try:
                order = orders.select_for_update().get(pk=sale_id)
            except SalesOrder.DoesNotExist as exc:
                raise NotFound('Sales order not found.') from exc
            if not claimed:
                return order, False
            if not order.warehouse_id:
                raise ValidationError({'warehouse': 'Set the warehouse on this sale before completing it.'})
            warehouse = WareHouse.objects.select_for_update().filter(pk=order.warehouse_id).first()
            if warehouse is None or not warehouse.is_active:
                raise ValidationError({'warehouse': 'Choose an active warehouse.'})
            items = list(order.items.order_by('line_number', 'pk').prefetch_related('combo_components'))
            if not items:
                raise ValidationError({'items': 'Add at least one sale item before completing.'})
            product_ids = {item.product_id for item in items}
            product_ids.update(part.product_id for item in items for part in item.combo_components.all())
            products = {product.pk: product for product in Product.objects.select_related('product_type')
                        .select_for_update(of=('self',)).filter(pk__in=product_ids).order_by('pk')}
            quantities = defaultdict(Decimal)
            for item in items:
                product = products.get(item.product_id)
                if product is not None and not product.can_transact:
                    raise ValidationError({'items': f'Line {item.line_number}: choose an individual, current product SKU.'})
                if product is None or item.unit_id != product.unit_id:
                    raise ValidationError({'items': f'Line {item.line_number}: the sale unit must match the product unit.'})
                if item.quantity <= 0:
                    raise ValidationError({'items': 'Sale quantities must be positive.'})
                for product_id, quantity in sold_stock(item, item.quantity, products):
                    quantities[product_id] += quantity
            deduct_stock(warehouse, quantities, products, actor, now)
            reprice_order_discounts(order, items)
            post_order(order, items, actor, date=timezone.localdate(now), source='sale',
                       precision=items[0].amount_precision)
            if settle is None:
                post_completed_sale_payment(order, scope, actor, date=timezone.localdate(now))
            else:
                settle(order, scope, actor)
            award_rewards(order, items)
            record_activity(order, 'completed', actor=actor)
            return order, True
    except OperationalError as exc:
        if is_lock_or_deadlock(exc):
            raise SaleBusy() from exc
        raise
    except IntegrityError as exc:
        raise SaleBusy('The sale could not be completed. Check the stock references and retry.') from exc
    except InvalidOperation as exc:
        raise ValidationError({'quantity': 'The stock quantity exceeds the database precision. The sale was not completed.'}) from exc


# Sales quotations


def require_permissions(user, permissions):
    if not has_role_permissions(user, permissions):
        raise PermissionDenied('Your role does not have permission for this quotation action.')


def lock_quotation(pk, scope):
    records = scoped_queryset(SalesQuotation.objects.filter(pk=pk), scope)
    # The no-op write serializes changes on SQLite, where select_for_update has no effect.
    records.update(status=F('status'))
    record = records.select_for_update().first()
    if record is None:
        raise NotFound('Quotation not found.')
    return record


def require_draft(quotation):
    if quotation.status != Status.DRAFT:
        raise QuotationConflict('Only draft quotations can be edited or deleted.')


@transaction.atomic
def create_quotation(user, validated_data, validate_fn, create_header_fn):
    lock_warehouse_scope(user)
    require_permissions(user, QUOTE_ADD)
    values = validate_fn(validated_data)
    items = values.pop('items')
    quotation = create_header_fn(values)
    for item in items:
        quotation.items.create(create_by=quotation.create_by, modified_by=quotation.modified_by, **item)
    return quotation


@transaction.atomic
def update_quotation(instance, user, validated_data, set_instance_fn, validate_fn, update_header_fn):
    scope = lock_warehouse_scope(user)
    require_permissions(user, ('sale.change_salesquotation',))
    quotation = lock_quotation(instance.pk, scope)
    set_instance_fn(quotation)
    values = validate_fn(validated_data)
    items = values.pop('items', None)
    if items is not None:
        replace_sales_lines(quotation, items, user.get_username(),
                            lambda action: require_permissions(user, (f'sale.{action}_salesquotationitem',)))
    return update_header_fn(quotation, values)


@transaction.atomic
def delete_quotation(pk, user):
    scope = lock_warehouse_scope(user)
    require_permissions(user, ('sale.delete_salesquotation',))
    current = lock_quotation(pk, scope)
    require_draft(current)
    if current.items.exists():
        require_permissions(user, ('sale.delete_salesquotationitem',))
        current.items.all().delete()
    current.delete()


def available_actions(quotation, user):
    actions = {
        Status.DRAFT: ('issue',),
        Status.ISSUED: ('accept', 'decline', 'revise') if not quotation.is_expired else ('revise',),
        Status.ACCEPTED: ('convert',),
        Status.DECLINED: ('revise',),
        Status.SUPERSEDED: ('revise',),
    }
    return [action for action in actions.get(quotation.status, ())
            if has_role_permissions(user, ACTION_PERMISSIONS[action])]


def eligible_lines(quotation):
    customer = Party.objects.select_for_update().filter(pk=quotation.customer_id, is_customer=True, is_active=True).first()
    if customer is None:
        raise ValidationError({'customer': 'Choose an active customer.'})
    warehouse = WareHouse.objects.select_for_update().filter(pk=quotation.warehouse_id, is_active=True).first()
    if warehouse is None:
        raise ValidationError({'warehouse': 'Choose an active warehouse.'})
    quotation.customer = customer
    quotation.warehouse = warehouse
    items = list(quotation.items.select_related('product', 'unit').select_for_update())
    if not items:
        raise ValidationError({'items': 'Add at least one product.'})
    for item in items:
        if item.unit_id != item.product.unit_id:
            raise ValidationError({'items': f'Line {item.line_number}: the quoted unit must match the current product unit.'})
    return items


def line_values(item):
    return {field: getattr(item, field) for field in LINE_FIELDS}


def sales_values(quotation, today):
    values = {field: getattr(quotation, field) for field in SALES_FIELDS}
    delivery = quotation.expected_delivery_date
    return {**values, 'order_date': today, 'expected_delivery_date': delivery if delivery and delivery >= today else None}


@transaction.atomic
def apply_quotation_action(actor, pk, action, *, payment_account=None):
    from tax_management.models import TaxDirection
    from tax_management.services.pricing import apply_order_rules, registration_for, save_order_pricing

    permissions = ACTION_PERMISSIONS[action]
    require_permissions(actor, permissions)
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, permissions)
    quotation = lock_quotation(pk, scope)
    username = actor.get_username()
    now = timezone.now()
    today = timezone.localdate(now)

    if action == 'issue':
        if quotation.status == Status.ISSUED:
            return quotation
        require_draft(quotation)
        if not quotation.order_date <= today <= quotation.valid_until:
            raise ValidationError({'valid_until': 'Issue the quotation within its validity period.'})
        items = eligible_lines(quotation)
        registration = registration_for(quotation.warehouse_id, today, lock=True)
        if registration:
            apply_order_rules(quotation, items, registration=registration, direction=TaxDirection.SALE, date=today)
            save_order_pricing(quotation, items)
        quotation.status = Status.ISSUED
        quotation.issued_at = now
        quotation.issued_by = username
        quotation.issued_document = document_context('quotation', quotation, items=items)
        fields = ['status', 'issued_at', 'issued_by', 'issued_document']
    elif action in ('accept', 'decline'):
        status = Status.ACCEPTED if action == 'accept' else Status.DECLINED
        if quotation.status == status:
            return quotation
        if quotation.status != Status.ISSUED or quotation.valid_until < today:
            raise QuotationConflict('Record responses to issued quotations within their validity period.')
        quotation.status = status
        quotation.responded_at = now
        quotation.responded_by = username
        fields = ['status', 'responded_at', 'responded_by']
    elif action == 'convert':
        if quotation.status == Status.CONVERTED:
            return quotation
        if quotation.status != Status.ACCEPTED:
            raise QuotationConflict('Accept the quotation before converting it to a sales order.')
        items = eligible_lines(quotation)
        account = lock_payment_account(scope, payment_account, quotation.warehouse_id)
        order = SalesOrder.objects.create(
            **sales_values(quotation, today), payment_account=account, notes=quotation.terms,
            create_by=username, modified_by=username,
        )
        bulk_create_with_audit(SalesOrderItem.objects, [
            SalesOrderItem(sales_order=order, create_by=username, modified_by=username, **line_values(item))
            for item in items
        ])
        registration = registration_for(order.warehouse_id, today, lock=True)
        if registration:
            order_items = list(order.items.all())
            apply_order_rules(order, order_items, registration=registration, direction=TaxDirection.SALE, date=today)
            save_order_pricing(order, order_items)
        quotation.status = Status.CONVERTED
        quotation.sales_order = order
        fields = ['status', 'sales_order']
    else:
        if quotation.status not in (Status.ISSUED, Status.DECLINED, Status.SUPERSEDED):
            raise QuotationConflict('Only issued, declined, or superseded quotations can be revised.')
        revision = SalesQuotation.objects.filter(revised_from=quotation).first()
        if revision is not None:
            if not scoped_queryset(SalesQuotation.objects.filter(pk=revision.pk), scope).exists():
                raise NotFound('Quotation revision not found.')
            return revision
        if quotation.status == Status.ISSUED:
            quotation.status = Status.SUPERSEDED
            quotation.modified_by = username
            quotation.save(update_fields=['status', 'modified_by', 'updated_at'])
        revision = SalesQuotation.objects.create(
            **sales_values(quotation, today), revised_from=quotation, valid_until=quotation_valid_until(today),
            terms=quotation.terms, notes=quotation.notes, create_by=username, modified_by=username,
        )
        bulk_create_with_audit(SalesQuotationItem.objects, [
            SalesQuotationItem(quotation=revision, create_by=username, modified_by=username, **line_values(item))
            for item in quotation.items.all()
        ])
        return revision

    quotation.modified_by = username
    quotation.save(update_fields=[*fields, 'modified_by', 'updated_at'])
    return quotation
