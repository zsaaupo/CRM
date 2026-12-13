"""POS pricing, parking and settlement. Only final checkout moves funds and stock."""
import hashlib
import json
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from uuid import uuid4

from django.conf import settings
from django.core.paginator import Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from accounting.models import AccountTransaction, MAX_AMOUNT, SalesPayment
from accounting.services import audit_fields, lock_payment_account, post_transaction
from inventory.models import Product
from people.models import Party
from tax_management.models import TaxDirection
from tax_management.services.pricing import apply_line_rule, calculate_shipping, registration_for, resolve_rules
from warehouse.models import WareHouse
from warehouse.scope import lock_warehouse_scope, scoped_queryset

from ..models import Coupon, GiftCard, PosSettings, PosTable, POSTicket, SalesOrder, SalesOrderItem, SalesOrderItemComponent
from ..permissions import POS_PERMS
from .combos import available_catalog, catalog_combo_counts, check_cart_stock, priced_recipes
from .instruments import CENT, Kind, consume_coupon, coupon_discount, move_card
from .promotions import apply_promotions
from .services import SaleBusy, complete_sale


ZERO = Decimal('0.00')


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def portable(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, cls=DjangoJSONEncoder).encode()).hexdigest()


def products():
    return Product.objects.regular_products().transaction_products().filter(
        currency_id=settings.INVENTORY_BASE_CURRENCY, currency__is_active=True, status_id='active', status__is_active=True,
    )


def unit_pricing(product, date):
    if product.has_active_promo(date):
        return product.promo_price, product.sale_price
    return product.sale_price, None


def price(product, date):
    unit_price, _ = unit_pricing(product, date)
    return unit_price


def catalog_product(product, date):
    unit_price, regular_unit_price = unit_pricing(product, date)
    image = product.display_image
    result = {
        'id': product.pk, 'name': product.name, 'sku': product.sku, 'unit': product.unit.code,
        'price': str(unit_price), 'image': image.url if image else '',
    }
    if regular_unit_price is not None:
        result['regular_unit_price'] = str(regular_unit_price)
    return result


def warehouse_for(scope, pk):
    warehouse = scoped_queryset(WareHouse.objects.filter(is_active=True), scope, 'pk').filter(pk=pk).first()
    if warehouse is None:
        raise NotFound('Choose an accessible active warehouse.')
    return warehouse


def pos_catalog(scope, warehouse_id, date, *, scan='', search='', category=None, brand=None, featured=False, page_number=None):
    warehouse = warehouse_for(scope, warehouse_id)
    rows = available_catalog(products(), warehouse).select_related('unit', 'product_type', 'variant_of')
    if scan:
        exact = rows.filter(barcode=scan)
        rows = exact if exact.exists() else rows.filter(sku__iexact=scan)
    else:
        rows = rows.filter(Q(name__icontains=search) | Q(sku__icontains=search))
        if category is not None:
            rows = rows.filter(category=category)
        if brand is not None:
            rows = rows.filter(brand=brand)
        if featured:
            rows = rows.filter(is_featured=True)
    page = Paginator(rows.order_by('name', 'pk'), 24).get_page(page_number)
    current = list(page)
    combo_counts = catalog_combo_counts(current, warehouse)
    results = [catalog_product(product, date) for product in current]
    for result in results:
        if result['id'] in combo_counts:
            result['available_combos'] = combo_counts[result['id']]
    return {
        'results': results,
        'page': page.number,
        'pages': page.paginator.num_pages,
        'managed_vat': registration_for(warehouse.pk, timezone.localdate()) is not None,
    }


def pos_customers(*, customer_id=None, search=''):
    rows = Party.objects.filter(is_customer=True, is_active=True)
    if customer_id is not None:
        rows = rows.filter(pk=customer_id)
    else:
        rows = rows.filter(Q(name__icontains=search) | Q(code__icontains=search) | Q(phone__icontains=search))
    return list(rows.order_by('name', 'pk').values('id', 'code', 'name')[:30])


def pos_quote(cart, scope):
    _, customer, _, summary = price_cart(cart, scope)
    balance = GiftCard.objects.filter(is_deposit=True, is_active=True, customer=customer).first() if customer else None
    summary['deposit_balance'] = str(balance.balance) if balance else '0.00'
    return summary


def ticket_info(ticket):
    from common.services.payment_checkout import active_ticket_payment

    attempt = active_ticket_payment(ticket)
    return dict(key=str(ticket.key), revision=ticket.revision, warehouse=ticket.warehouse_id,
                status='completed' if ticket.order_id else 'cancelled' if ticket.cancelled else
                'payment_pending' if attempt else 'draft',
                payment=str(attempt.pk) if attempt else None,
                order=ticket.order_id, number=ticket.receipt.get('number'), updated=ticket.updated_at)


def pos_history(scope, user, warehouse_id, *, page_number=None):
    warehouse = warehouse_for(scope, warehouse_id)
    rows = POSTicket.objects.filter(warehouse=warehouse, cashier=user, cancelled=False).order_by('-updated_at', 'key')
    page = Paginator(rows, 20).get_page(page_number)
    return {'results': [ticket_info(ticket) for ticket in page], 'page': page.number, 'pages': page.paginator.num_pages}


@transaction.atomic
def cancel_pos_ticket(user, key, revision):
    from common.services.payment_checkout import BLOCKING

    scope = lock_warehouse_scope(user)
    if not has_role_permissions(user, POS_PERMS):
        raise PermissionDenied()
    rows = POSTicket.objects.filter(cashier=user)
    if not scoped_queryset(rows, scope).filter(key=key, order__isnull=True, revision=revision).exclude(
            gateway_attempts__status__in=BLOCKING).update(cancelled=True):
        raise SaleBusy('Draft changed. Reload recent transactions.')


def price_cart(cart, scope, *, lock=False, reserved_table_name=None, require_stock=False):
    from tax_management.services.posting import open_period

    warehouse = warehouse_for(scope, cart['warehouse'])
    table_name = reserved_table_name
    if cart.get('table') and table_name is None:
        if not PosSettings.objects.filter(pk=1, table_management=True).exists():
            raise ValidationError({'table': 'Table selection is disabled.'})
        tables = PosTable.objects.filter(pk=cart['table'], warehouse=warehouse, is_active=True)
        table = (tables.select_for_update() if lock else tables).first()
        if table is None:
            raise ValidationError({'table': 'Choose an active table in this warehouse.'})
        table_name = table.name
    customer = None
    if cart['customer']:
        customers = Party.objects.filter(pk=cart['customer'], is_customer=True, is_active=True)
        customer = (customers.select_for_update() if lock else customers).first()
        if customer is None:
            raise ValidationError('Choose an active customer.')
    catalog = products().filter(pk__in=[row['product'] for row in cart['items']]).select_related('product_type').order_by('pk')
    indexed = {p.pk: p for p in (catalog.select_for_update(of=('self',)) if lock else catalog)}
    today = timezone.localdate()
    registration = registration_for(warehouse.pk, today, lock=lock)
    if registration and cart['date'] != today:
        raise ValidationError({'date': 'Use the current date for VAT-managed POS sales.'})
    if registration and cart['tax_rate'] is not None:
        raise ValidationError({'tax_rate': 'This warehouse uses configured VAT rules. Clear the manual tax rate.'})
    if registration:
        open_period(registration, today, lock=lock)
    rules = resolve_rules(registration, TaxDirection.SALE, today, indexed, cart['shipping']) if registration else {}
    recipes = priced_recipes(indexed.values())
    lines = []
    regular_prices = {}
    for number, row in enumerate(cart['items'], 1):
        product = indexed.get(row['product'])
        if product is None:
            raise ValidationError('A product is no longer available in the POS catalog.')
        if product.pk in recipes and row['quantity'] != row['quantity'].to_integral_value():
            raise ValidationError({'items': f'Enter a whole number of combos for {product.sku}.'})
        unit_price, regular_unit_price = unit_pricing(product, cart['date'])
        if regular_unit_price is not None:
            regular_prices[product.pk] = str(regular_unit_price)
        if row['unit_discount'] > unit_price:
            raise ValidationError(f'Discount exceeds the price of {product.sku}.')
        line = SalesOrderItem(line_number=number, product=product, unit_id=product.unit_id, description=product.name,
                              quantity=row['quantity'], unit_price=unit_price, pos_line=True,
                              discount_amount=(row['unit_discount'] * row['quantity']).quantize(Decimal('.0001'), rounding=ROUND_DOWN),
                              tax_rate=product.product_tax if cart['tax_rate'] is None else cart['tax_rate'])
        if registration:
            apply_line_rule(line, rules)
        lines.append(line)
    apply_promotions(lines, customer_id=customer.pk if customer else None, sale_date=cart['date'], exchange_rate=1)
    bases = [line.line_total if line.tax_inclusive else line.net_amount for line in lines]
    subtotal = sum(bases, ZERO)
    discount = cart['discount']
    if cart['discount_type'] == 'percentage':
        discount = money(subtotal * discount / 100)
    if discount > subtotal:
        raise ValidationError('Order discount exceeds the subtotal.')
    eligible = subtotal - discount
    coupon_value = ZERO
    if cart['coupon']:
        coupons = Coupon.objects.filter(code=cart['coupon'])
        coupon = (coupons.select_for_update() if lock else coupons).first()
        if coupon is None:
            raise ValidationError('Unknown coupon code.')
        coupon_value = coupon_discount(coupon, eligible)
        if not coupon_value:
            raise ValidationError('Coupon discount rounds to zero.')
    # Allocate rounded cumulative shares; the last line absorbs the rounding remainder.
    running = allocated = tax = ZERO
    details = []
    for line, base in zip(lines, bases):
        running += base
        target = money((discount + coupon_value) * running / subtotal) if subtotal else ZERO
        gross = line.quantity * line.unit_price
        line.discount_amount = min(line.discount_amount + target - allocated,
                                   gross.quantize(Decimal('.0001'), rounding=ROUND_DOWN) - line.promotion_amount)
        allocated = target
        net, line_tax, total = line.calculate_amounts()
        floor = line.product.minimum_sale_price
        if floor and (total if line.tax_inclusive else net) < money(floor * line.quantity):
            raise ValidationError(f'{line.product.sku} would be below its minimum sale price.')
        if total > MAX_AMOUNT or line.discount_amount >= Decimal('1e14'):
            raise ValidationError('Line exceeds the supported amount.')
        tax += line_tax
        details.append(dict(product=line.product_id, name=line.description, sku=line.product.sku,
                            quantity=line.quantity, unit_price=line.unit_price, subtotal=base, net=net,
                            tax=line_tax, tax_rate=line.tax_rate, total=total))
        if registration:
            rule = rules[line.product_id]
            details[-1].update(vat_rule=rule.pk, vat_class=rule.classification, vat_inclusive=rule.inclusive)
        if line.discount_rule_id:
            details[-1].update(promotion_rule=line.discount_rule_id, promotion=line.promotion_amount)
        if line.product_id in recipes:
            details[-1]['components'] = recipes[line.product_id]
    if recipes or require_stock:
        check_cart_stock(warehouse, details)
    shipping_tax = ZERO
    shipping_total = cart['shipping']
    if registration:
        _, shipping_tax, shipping_total = calculate_shipping(cart['shipping'], rules, CENT)
    total = sum((row['total'] for row in details), shipping_total)
    if total > MAX_AMOUNT:
        raise ValidationError('Sale exceeds the supported amount.')
    summary = portable(dict(items=details, subtotal=subtotal, discount=discount, coupon=coupon_value, tax=tax + shipping_tax,
                            shipping=cart['shipping'], total=total, currency=settings.INVENTORY_BASE_CURRENCY))
    if registration:
        included = sum((row['tax'] for row in details if row['vat_inclusive']), ZERO)
        if cart['shipping'] and rules[None].inclusive:
            included += shipping_tax
        summary.update(vat_included=str(included), shipping_vat_rule=rules[None].pk if cart['shipping'] else None)
    promotion = sum((line.promotion_amount for line in lines), ZERO)
    if promotion:
        summary['promotion'] = str(money(promotion))
    summary['quote'] = digest([cart, summary])
    # Display metadata must not invalidate quotes already attached to online payments.
    for item in summary['items']:
        if item['product'] in regular_prices:
            item['regular_unit_price'] = regular_prices[item['product']]
    if table_name is not None:
        summary['table'] = table_name
    return warehouse, customer, lines, summary


def settle_tenders(order, scope, actor, tenders, total):
    if sum((p['amount'] for p in tenders), ZERO) != total:
        raise ValidationError('Tender amounts must equal the grand total.')
    receipt = []
    for p in tenders:
        method, amount = p['method'], p['amount']
        row = dict(method=method, amount=amount, reference=p['reference'])
        if p['received'] is not None and method != 'cash':
            raise ValidationError('Only cash accepts an amount received.')
        if method in ('gift_card', 'deposit'):
            if method == 'deposit':
                card = GiftCard.objects.filter(is_deposit=True, customer_id=order.customer_id).first()
            else:
                card = GiftCard.objects.filter(is_deposit=False, card_no=p.get('card_no', '')).first()
            if card is None:
                raise ValidationError('No matching stored balance was found.')
            move_card(card.pk, Kind.REDEEM, amount, actor, uuid4(), sale=order, owner_user_id=actor.pk)
            row['reference'] = 'Ending ' + card.card_no[-4:]
        else:
            account = lock_payment_account(scope, p['account'], order.warehouse_id)
            if account.type != ('cash' if method == 'cash' else 'bank'):
                raise ValidationError(f'Choose a compatible account for {method}.')
            if method != 'cash' and not p['reference']:
                raise ValidationError('Enter the terminal or cheque reference.')
            if method == 'cash':
                received = amount if p['received'] is None else p['received']
                if received < amount:
                    raise ValidationError('Cash received is less than the cash tender.')
                row.update(received=received, change=received - amount)
            payment = SalesPayment.objects.create(sales_order=order, amount=amount, account=account, date=order.order_date,
                                                  method=account.type, reference=p['reference'] or order.order_number,
                                                  **audit_fields(actor))
            post_transaction(account, AccountTransaction.Direction.INFLOW, actor, date=order.order_date,
                             amount=amount, sales_payment=payment)
            row['account'] = account.name
        receipt.append(portable(row))
    return receipt


@transaction.atomic
def save_ticket(actor, data, *, checkout=False, gateway_attempt=None):
    from common.services.payment_checkout import active_ticket_payment, post_gateway_tender

    scope = lock_warehouse_scope(actor)
    if not has_role_permissions(actor, POS_PERMS):
        raise PermissionDenied()
    cart = data['cart']
    warehouse = warehouse_for(scope, cart['warehouse'])
    POSTicket.objects.filter(pk=data['key']).update(revision=F('revision'))
    ticket, _ = POSTicket.objects.select_for_update().get_or_create(
        key=data['key'], defaults={'cashier': actor, 'warehouse': warehouse})
    if ticket.cashier_id != actor.pk or ticket.warehouse_id != warehouse.pk:
        raise NotFound('Ticket not found.')
    if active_ticket_payment(ticket, gateway_attempt.pk if gateway_attempt else None):
        raise SaleBusy('An online payment is still being resolved for this ticket.')
    signature = digest(data)
    if not ticket.cancelled and ticket.request_digest == signature:
        return ticket
    if ticket.order_id or ticket.cancelled or ticket.revision != data['revision']:
        raise SaleBusy('Ticket has changed. Reopen it from recent transactions.')
    reserved_table_name = ticket.cart.get('_reserved_table_name') if gateway_attempt else None
    warehouse, customer, lines, summary = price_cart(cart, scope, lock=checkout, reserved_table_name=reserved_table_name)
    ticket.cart = portable(cart)
    if checkout:
        if data['quote'] != summary['quote']:
            raise SaleBusy('Prices have changed. Refresh the quote and confirm the new total.')
        audit = audit_fields(actor)
        order = SalesOrder.objects.create(customer=customer, warehouse=warehouse, order_date=cart['date'],
                                          currency_id=settings.INVENTORY_BASE_CURRENCY, exchange_rate=1,
                                          shipping_cost=cart['shipping'], **audit)
        component_snapshots = []
        for line, item in zip(lines, summary['items'], strict=True):
            line.sales_order = order
            line.create_by = line.modified_by = actor.get_username()
            line.save()
            component_snapshots.extend(
                SalesOrderItemComponent(sale_item=line, product_id=part['product'], unit_id=part['unit'],
                                        quantity=Decimal(part['quantity']))
                for part in item.get('components', [])
            )
        if component_snapshots:
            SalesOrderItemComponent.objects.bulk_create(component_snapshots)
        if cart['coupon']:
            consume_coupon(cart['coupon'], order, Decimal(summary['subtotal']) - Decimal(summary['discount']))

        def settle(sale, locked_scope, user):
            tenders = (post_gateway_tender(gateway_attempt, sale, locked_scope, user) if gateway_attempt else
                       settle_tenders(sale, locked_scope, user, data['tenders'], sale.grand_total))
            ticket.receipt = dict(summary, tenders=tenders,
                                  number=sale.order_number, warehouse=warehouse.name, customer=customer.name if customer else 'Walk-in',
                                  cashier=actor.get_username(), date=cart['date'].isoformat(), coupon_code=cart['coupon'])
            if document := getattr(sale, 'taxdocument', None):
                ticket.receipt['vat_invoice'] = document.number

        complete_sale(actor, order.pk, settle=settle)
        ticket.order = order
    ticket.request_digest = signature
    ticket.revision += 1
    ticket.save()
    return ticket


def get_pos_ticket(scope, user, key):
    rows = POSTicket.objects.filter(cashier=user)
    return get_object_or_404(scoped_queryset(rows, scope), key=key)
