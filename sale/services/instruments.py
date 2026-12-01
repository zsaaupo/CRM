"""Stored value and coupon operations shared by management and POS checkout."""
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image, ImageDraw, ImageFont
from rest_framework.exceptions import ValidationError

from account.permissions import has_role_permissions
from accounting.models import GiftCardLiabilityEntry
from common.csv_files import csv_response
from common.services.code import FORMATS, generate_code
from report.rendering import render_pdf
from warehouse.stock_count_files import csv_text, xlsx_response

from ..models import Coupon, CouponRedemption, GiftCard, GiftCardTransaction


CENT = Decimal('0.01')
MAX_VALUE = Decimal('9999999999.99')
Kind = GiftCardTransaction.Kind

CARD_COLUMNS = {'card_no': 'Card number', 'owner': 'Owner', 'amount': 'Loaded', 'expense': 'Spent',
                'balance': 'Balance', 'created_by': 'Issued by', 'expired_date': 'Expires', 'status': 'Status'}
COUPON_COLUMNS = {'code': 'Code', 'kind': 'Discount type', 'value': 'Value', 'quantity': 'Total uses',
                  'used': 'Used', 'remaining': 'Available', 'status': 'Status'}


def has_instrument_permission(user, action, is_card):
    model = 'giftcard' if is_card else 'coupon'
    return has_role_permissions(user, (f'sale.{action}_{model}',))


def require_instrument_permission(user, action, is_card):
    if not has_instrument_permission(user, action, is_card):
        raise PermissionDenied


def insert_coded(model, purpose, supplied, **fields):
    column = FORMATS[purpose].field
    for _ in range(5):
        code = supplied or generate_code(purpose)
        try:
            with transaction.atomic():
                return model.objects.create(**{column: code}, **fields)
        except IntegrityError:
            if not model.objects.filter(**{column: code}).exists():
                raise
            if supplied:
                raise ValidationError({column: 'This code is already in use.'})
    raise ValidationError('Code generation was busy. Try again.')


def coupon_discount(coupon, subtotal):
    if not coupon.is_active or coupon.used >= coupon.quantity:
        raise ValidationError('Coupon is inactive or exhausted.')
    if subtotal <= 0:
        raise ValidationError('A coupon requires a positive eligible subtotal.')
    discount = coupon.value if coupon.kind == Coupon.Kind.FLAT else subtotal * coupon.value / 100
    return min(subtotal, discount.quantize(CENT, rounding=ROUND_HALF_UP))


@transaction.atomic
def consume_coupon(code, sale, subtotal):
    """Call with the server-priced subtotal inside the sale completion transaction."""
    coupons = Coupon.objects.filter(code=code.upper())
    coupons.update(used=F('used'))  # Serialize the read on SQLite as well.
    coupon = coupons.select_for_update().first()
    if not coupon or sale.currency_id != settings.INVENTORY_BASE_CURRENCY:
        raise ValidationError('Invalid coupon or sale currency.')
    previous = CouponRedemption.objects.filter(sale=sale).first()
    if previous:
        if previous.coupon_id != coupon.pk:
            raise ValidationError('This sale already used a different coupon.')
        return previous
    discount = coupon_discount(coupon, subtotal)
    if not discount:
        raise ValidationError('The rounded discount is zero.')
    updated = coupons.filter(is_active=True, used__lt=F('quantity')).update(used=F('used') + 1)
    if not updated:
        raise ValidationError('Coupon has no remaining uses.')
    return CouponRedemption.objects.create(coupon=coupon, sale=sale, discount=discount)


def record_entry(card, kind, amount, actor, key, sale=None, sale_return=None):
    entry = card.entries.create(kind=kind, amount=amount, balance_after=card.balance, created_by=actor,
                                request_key=key, sale=sale, sale_return=sale_return)
    GiftCardLiabilityEntry.objects.create(transaction=entry, movement=-amount if kind == Kind.REDEEM else amount)
    return entry


@transaction.atomic
def issue_card(data, actor):
    fields = data.copy()
    key = fields.pop('request_key', None) or uuid4()
    previous = GiftCardTransaction.objects.filter(request_key=key).select_related('card').first()
    if previous:
        card = previous.card
        if (previous.kind == Kind.ISSUE and previous.created_by_id == actor.pk and previous.amount == fields['amount']
                and card.is_deposit == fields.get('is_deposit', False)
                and card.customer == fields.get('customer') and card.user == fields.get('user')
                and card.expired_date == fields['expired_date'] and fields.get('card_no') in ('', None, card.card_no)):
            return card
        raise ValidationError('This request key was already used.')
    card = insert_coded(GiftCard, 'gift_card', fields.pop('card_no', None), created_by=actor, **fields)
    record_entry(card, Kind.ISSUE, card.amount, actor, key)
    return card


def validate_card(card, customer_id=None, owner_user_id=None):
    if not card.is_active or card.expired_date < timezone.localdate():
        raise ValidationError('Gift card is inactive or expired.')
    if getattr(settings, 'POS_STRICT_GIFT_CARD_OWNER', True):
        if card.customer_id and card.customer_id != customer_id or card.user_id and card.user_id != owner_user_id:
            raise ValidationError('Gift card belongs to a different owner.')
    if card.balance <= 0:
        raise ValidationError('Insufficient gift card balance.')


@transaction.atomic
def move_card(card_id, kind, amount, actor, key, *, sale=None, sale_return=None, owner_user_id=None):
    """Checkout passes its tender amount and verified purchaser identity in its outer transaction."""
    if amount <= 0 or amount > MAX_VALUE or amount != amount.quantize(CENT):
        raise ValidationError('Enter a positive amount with at most two decimal places.')
    cards = GiftCard.objects.filter(pk=card_id)
    cards.update(expense=F('expense'))  # First write also locks the balance on SQLite.
    card = cards.select_for_update().get()
    old = GiftCardTransaction.objects.filter(request_key=key).first()
    if old:
        if (old.card_id, old.kind, old.amount, old.created_by, old.sale, old.sale_return) != (
                card_id, kind, amount, actor, sale, sale_return):
            raise ValidationError('This request key was already used.')
        return old
    if sale and sale.currency_id != settings.INVENTORY_BASE_CURRENCY:
        raise ValidationError('Gift card tender requires a base-currency sale.')
    if kind == Kind.RECHARGE:
        if not card.is_active or card.expired_date < timezone.localdate() or card.amount + amount > MAX_VALUE:
            raise ValidationError('Card cannot accept this recharge.')
        cards.update(amount=F('amount') + amount)
    elif kind == Kind.REDEEM and sale:
        validate_card(card, sale.customer_id, owner_user_id)
        if card.entries.filter(kind=kind, sale=sale).exists():
            raise ValidationError('This card was already applied to the sale.')
        if not cards.filter(amount__gte=card.expense + amount, expense=card.expense).update(expense=card.expense + amount):
            raise ValidationError('Insufficient gift card balance.')
    elif kind == Kind.REFUND and sale and sale_return and sale_return.sales_order_id == sale.pk:
        redeemed = card.entries.filter(sale=sale, kind=Kind.REDEEM).aggregate(total=Sum('amount'))['total'] or 0
        refunded = card.entries.filter(sale=sale, kind=Kind.REFUND).aggregate(total=Sum('amount'))['total'] or 0
        if amount > redeemed - refunded or card.entries.filter(kind=kind, sale_return=sale_return).exists():
            raise ValidationError('Refund exceeds the remaining gift card tender or was already posted.')
        cards.update(expense=F('expense') - amount)
    else:
        raise ValidationError('Invalid gift card transaction.')
    card.refresh_from_db()
    return record_entry(card, kind, amount, actor, key, sale, sale_return)


def card_data(card):
    owner = card.customer or card.user
    return dict(id=card.pk, card_no=card.card_no, owner=str(owner) if owner else 'Bearer',
                amount=format(card.amount, '.2f'), expense=format(card.expense, '.2f'), balance=format(card.balance, '.2f'),
                expired_date=card.expired_date.isoformat(), created_by=card.created_by.get_username(),
                status='Inactive' if not card.is_active else 'Expired' if card.expired_date < timezone.localdate() else 'Active')


def coupon_data(coupon):
    return dict(id=coupon.pk, code=coupon.code, kind=coupon.kind, value=format(coupon.value, '.2f'),
                quantity=coupon.quantity, used=coupon.used, remaining=coupon.quantity - coupon.used,
                status='Inactive' if not coupon.is_active else 'Exhausted' if coupon.used == coupon.quantity else 'Active')


def list_instruments(is_card, params):
    search = params.get('search', '').strip()
    columns = CARD_COLUMNS if is_card else COUPON_COLUMNS
    fields = {key: key for key in columns}
    if is_card:
        records = GiftCard.objects.select_related('created_by', 'user', 'customer').annotate(net=F('amount') - F('expense'))
        if search:
            records = records.filter(Q(card_no__icontains=search) | Q(customer__name__icontains=search)
                                     | Q(user__username__icontains=search) | Q(created_by__username__icontains=search))
        records = records.annotate(owner_name=Coalesce('customer__name', 'user__username', Value('Bearer')),
                                   state=Case(When(is_active=False, then=Value('Inactive')),
                                              When(expired_date__lt=timezone.localdate(), then=Value('Expired')),
                                              default=Value('Active'), output_field=CharField()))
        fields.update(balance='net', owner='owner_name', created_by='created_by__username', status='state')
        totals = {key: format(value or 0, '.2f') for key, value in
                  records.aggregate(amount=Sum('amount'), expense=Sum('expense'), balance=Sum('net')).items()}
    else:
        records = Coupon.objects.filter(code__icontains=search).annotate(available=F('quantity') - F('used'))
        fields.update(remaining='available', status='is_active')
        totals = {}
    sort = params.get('sort_by', 'id')
    direction = params.get('sort_dir', 'desc')
    size = params.get('per_page', '10')
    if sort not in {*fields, 'id', 'created_at'} or direction not in ('asc', 'desc') or size not in ('10', '25', '50', 'all'):
        raise ValidationError('Invalid sort order or page size.')
    order = ('-' if direction == 'desc' else '') + fields.get(sort, sort)
    pager = Paginator(records.order_by(order, 'id'), max(1, records.count()) if size == 'all' else int(size))
    page = pager.get_page(params.get('page', 1))
    data = [card_data(row) if is_card else coupon_data(row) for row in page]
    return dict(data=data, totals=totals, currency=settings.INVENTORY_BASE_CURRENCY,
                meta=dict(current_page=page.number, pages=pager.num_pages, total_entries=pager.count))


def export_instruments_table(report, params, is_card):
    columns = CARD_COLUMNS if is_card else COUPON_COLUMNS
    selected = set(params.getlist('selected'))
    rows = [[str(row[key]) for key in columns] for row in report['data'] if not selected or str(row['id']) in selected]
    headers = list(columns.values())
    name = 'gift-cards' if is_card else 'coupons'
    kind = params['export']
    if kind == 'csv':
        return csv_response(name + '.csv', headers, [[csv_text(cell) for cell in row] for row in rows])
    if kind == 'xlsx':
        return xlsx_response(name + '.xlsx', headers, rows, sheet_name='Gift cards' if is_card else 'Coupons')
    if kind == 'pdf':
        pdf = render_pdf(dict(company={}, headers=headers, rows=rows, title=name.replace('-', ' ').title()),
                         'sale/instrument_export.html')
        return HttpResponse(pdf, content_type='application/pdf',
                            headers={'Content-Disposition': f'attachment; filename="{name}.pdf"'})
    raise ValidationError('Invalid export format.')


@transaction.atomic
def deactivate_instruments(is_card, raw_ids):
    model = GiftCard if is_card else Coupon
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValidationError('Select at least one record.')
    try:
        ids = {int(value) for value in raw_ids}
    except (TypeError, ValueError):
        raise ValidationError('Invalid selection.')
    records = model.objects.filter(pk__in=ids)
    records.update(is_active=F('is_active'))
    if is_card and records.filter(entries__kind=Kind.REDEEM).exists():
        raise ValidationError('Only unused gift cards can be deactivated.')
    if records.update(is_active=False) != len(ids):
        raise ValidationError('Unknown selection.')
    return len(ids)


@transaction.atomic
def manage_gift_card_action(pk, action, data, user, checked_fn, amount_form_cls, expiry_form_cls):
    card = get_object_or_404(GiftCard, pk=pk)
    if action == 'recharge':
        cleaned = checked_fn(amount_form_cls(data))
        move_card(pk, Kind.RECHARGE, cleaned['amount'], user, cleaned.get('request_key') or uuid4())
    elif action == 'expiry':
        if card.is_deposit:
            raise ValidationError('Customer deposits have no expiration date.')
        cleaned = checked_fn(expiry_form_cls(data))
        GiftCard.objects.filter(pk=pk).update(expired_date=cleaned['expired_date'])
    else:
        raise ValidationError('Unknown action.')
    card.refresh_from_db()
    return card_data(card)


def render_gift_card_image(card):
    canvas = Image.new('RGB', (1000, 600), '#123a34')
    draw = ImageDraw.Draw(canvas)
    fonts = settings.BASE_DIR / 'report/static/report/fonts'

    def label(x, y, value, size, color='#fff7e2', bold=False):
        font = ImageFont.truetype(str(fonts / ('NotoSans-SemiBold.ttf' if bold else 'NotoSans-Regular.ttf')), size)
        draw.text((x, y), value, fill=color, font=font)

    for radius in (130, 170, 210, 250):
        draw.ellipse((885 - radius, 45 - radius, 885 + radius, 45 + radius), outline='#487567', width=2)
    label(58, 42, 'eManager', 30)
    label(58, 125, 'Customer deposit' if card.is_deposit else 'Gift card', 88, bold=True)
    label(60, 300, ' '.join(card.card_no[i:i + 4] for i in range(0, 16, 4)), 55)
    draw.line((60, 440, 940, 440), fill='#739485', width=2)
    label(60, 462, 'VALID THROUGH', 20)
    label(60, 501, 'No expiry' if card.is_deposit else card.expired_date.strftime('%d %b %Y'), 34)
    label(670, 462, 'BALANCE', 20)
    label(670, 510, f'{settings.INVENTORY_BASE_CURRENCY} {card.balance:,.2f}', 26)
    output = BytesIO()
    canvas.save(output, format='PNG')
    return output.getvalue()
