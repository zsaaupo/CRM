"""Create and verify gateway attempts around the existing POS settlement transaction."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from account.permissions import has_role_permissions
from accounting.models import AccountTransaction, SalesPayment
from accounting.services import audit_fields, lock_payment_account, post_transaction
from common.models import GatewayRefund, PaymentAttempt
from sale.models import POSTicket
from sale.permissions import POS_PERMS
from warehouse.models import Stock
from warehouse.scope import lock_warehouse_scope, scoped_queryset, warehouse_scope

from . import sslcommerz
from .payment_gateways import POS_SCOPE, callback_origin, checkout_credentials, checkout_gateways, decrypt_credentials


Status = PaymentAttempt.Status
BLOCKING = (Status.STARTING, Status.PENDING, Status.REVIEW)
POS_PAYMENT_VIEW = 'common.view_paymentattempt'
POS_PAYMENT_CHANGE = 'common.change_paymentattempt'


def active_ticket_payment(ticket, exclude=None):
    return PaymentAttempt.objects.filter(ticket=ticket, status__in=BLOCKING).exclude(pk=exclude).first()


def require_pos(user):
    if not has_role_permissions(user, POS_PERMS):
        raise PermissionDenied()
    return warehouse_scope(user)


def payment_customer(mode, details):
    defaults = {'name': 'Sandbox Customer', 'email': 'sandbox@example.com', 'phone': '01700000000',
                'address': 'Dhaka', 'city': 'Dhaka', 'postcode': '1000', 'country': 'Bangladesh'}
    values = {**defaults, **details} if mode == 'sandbox' else details
    if defaults.keys() - values.keys() or not all(values.values()):
        raise ValidationError({'customer_details': 'Enter the customer contact and billing details.'})
    return {'cus_name': values['name'], 'cus_email': values['email'], 'cus_phone': values['phone'],
            'cus_add1': values['address'], 'cus_city': values['city'], 'cus_postcode': values['postcode'],
            'cus_country': values['country']}


@transaction.atomic
def reserve_attempt(actor, data):
    from sale.services.pos import portable, price_cart, warehouse_for
    from sale.services.services import SaleBusy

    scope = lock_warehouse_scope(actor)
    if not has_role_permissions(actor, POS_PERMS):
        raise PermissionDenied()
    cart = data['cart']
    warehouse = warehouse_for(scope, cart['warehouse'])
    POSTicket.objects.filter(pk=data['key']).update(revision=F('revision'))
    ticket, _ = POSTicket.objects.select_for_update().get_or_create(
        pk=data['key'], defaults={'cashier': actor, 'warehouse': warehouse})
    if ticket.cashier_id != actor.pk or ticket.warehouse_id != warehouse.pk:
        raise NotFound('Ticket not found.')
    existing = PaymentAttempt.objects.filter(ticket=ticket, ticket_revision=data['revision']).first()
    if existing:
        if existing.quote != data['quote'] or existing.gateway_id != data['provider']:
            raise SaleBusy('A different payment already uses this ticket revision.')
        return existing, None
    if ticket.cancelled or ticket.order_id or ticket.revision != data['revision'] or active_ticket_payment(ticket):
        raise SaleBusy('Reload the ticket before starting another payment.')
    gateway = checkout_gateways(POS_SCOPE, warehouse.pk, scope).filter(pk=data['provider']).first()
    if gateway is None:
        raise ValidationError({'provider': 'This gateway is unavailable for POS at this warehouse.'})
    checkout_credentials(gateway)
    token = gateway.credentials[gateway.mode]['token']
    customer = payment_customer(gateway.mode, data['customer_details'])
    _, _, _, summary = price_cart(cart, scope, lock=True)
    if summary['quote'] != data['quote']:
        raise SaleBusy('Prices have changed. Refresh the quote and confirm the new total.')
    product_ids = [item['product'] for item in cart['items']]
    stock = dict(Stock.objects.filter(warehouse=warehouse, product_id__in=product_ids)
                 .values_list('product_id', 'quantity'))
    if any(stock.get(item['product'], 0) < item['quantity'] for item in cart['items']):
        raise ValidationError({'cart': 'Some quantities are no longer in stock.'})
    amount = Decimal(summary['total'])
    if not Decimal('10') <= amount <= Decimal('500000'):
        raise ValidationError({'amount': 'SSLCommerz accepts BDT 10.00 to BDT 500,000.00.'})
    ticket.cart = portable(cart)
    if 'table' in summary:
        ticket.cart['_reserved_table_name'] = summary['table']
    ticket.revision += 1
    ticket.request_digest = ''
    ticket.save(update_fields=['cart', 'revision', 'request_digest', 'updated_at'])
    attempt = PaymentAttempt.objects.create(
        gateway=gateway, scope_id=POS_SCOPE, ticket=ticket, ticket_revision=data['revision'],
        clearing_account_id=gateway.clearing_account_id, mode=gateway.mode, credential_snapshot=token,
        quote=data['quote'], merchant_reference='CRM' + uuid4().hex[:27], amount=amount, currency=summary['currency'],
    )
    return attempt, customer


def start_attempt(actor, data):
    attempt, customer = reserve_attempt(actor, data)
    if customer is None:
        return attempt
    origin = callback_origin()
    ipn = origin + reverse('common:gateway-ipn', args=[attempt.pk]) if origin.startswith('https://') else ''
    url, methods = sslcommerz.create_session(
        attempt, decrypt_credentials(attempt.credential_snapshot), customer,
        origin + reverse('common:gateway-return', args=[attempt.pk]),
        ipn, len(data['cart']['items']),
    )
    PaymentAttempt.objects.filter(pk=attempt.pk, status=Status.STARTING).update(
        status=Status.PENDING if url else Status.FAILED, checkout_url=url, checkout_methods=methods)
    attempt.refresh_from_db()
    return attempt


def cashier_attempts(actor):
    return scoped_queryset(PaymentAttempt.objects.filter(ticket__cashier=actor), require_pos(actor), 'ticket__warehouse_id')


def finance_attempts(actor):
    return scoped_queryset(PaymentAttempt.objects.all(), warehouse_scope(actor), 'ticket__warehouse_id')


def provider_amount(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and 0 <= result <= Decimal('99999999999.99') and result == round(result, 2) else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def refresh_attempt(attempt, *, validation_id='', retry_review=False):
    if attempt.status in (Status.COMPLETED, Status.REFUNDED):
        return attempt
    reply = sslcommerz.verify(attempt, decrypt_credentials(attempt.credential_snapshot), validation_id)
    if (not validation_id and (not reply or reply.get('status') in ('PROCESSING', 'UNATTEMPTED'))
            and attempt.status == Status.STARTING and attempt.created_at < timezone.now() - timedelta(minutes=2)):
        # An unreleased checkout URL cannot have been used. Keep later notices recoverable.
        PaymentAttempt.objects.filter(pk=attempt.pk, status=Status.STARTING, checkout_url='').update(
            status=Status.FAILED, updated_at=timezone.now())
        attempt.refresh_from_db()
    if not reply:
        return attempt
    return apply_verification(attempt, reply, retry_review=retry_review)


@transaction.atomic
def apply_verification(previous, reply, *, retry_review=False):
    from sale.serializers import CartInput
    from sale.services.pos import save_ticket
    from sale.services.services import SaleBusy

    lock_warehouse_scope_for_completion = reply.get('status') in ('VALID', 'VALIDATED')
    if lock_warehouse_scope_for_completion:
        try:
            lock_warehouse_scope(previous.ticket.cashier)
        except PermissionDenied:
            pass  # Persist the verified collection for finance even if the cashier lost access.
    POSTicket.objects.filter(pk=previous.ticket_id).update(revision=F('revision'))
    attempt = PaymentAttempt.objects.select_for_update().select_related('ticket', 'ticket__cashier').get(pk=previous.pk)
    if attempt.status in (Status.COMPLETED, Status.REFUNDED):
        return attempt
    if reply.get('tran_id') != attempt.merchant_reference:
        return attempt
    status = reply.get('status')
    if status in ('FAILED', 'CANCELLED', 'EXPIRED') and attempt.status in (Status.STARTING, Status.PENDING):
        attempt.status = Status.FAILED if status == 'FAILED' else Status.CANCELLED
        attempt.save(update_fields=['status', 'updated_at'])
        return attempt
    if status not in ('VALID', 'VALIDATED') or (attempt.status == Status.REVIEW and not retry_review):
        return attempt
    reference = reply.get('bank_tran_id')
    if isinstance(reference, str) and 0 < len(reference) <= 100:
        attempt.provider_reference = reference
    method = reply.get('card_type')
    if isinstance(method, str):
        attempt.provider_method = ' '.join(method.split())[:100]
    attempt.provider_net_amount = provider_amount(reply.get('store_amount'))
    amount = provider_amount(reply.get('amount'))
    attempt.provider_gross_amount = amount
    if amount != attempt.amount or reply.get('currency') != attempt.currency or not attempt.provider_reference:
        reason = 'Provider reference, amount or currency requires review.'
    elif str(reply.get('risk_level')) != '0':
        reason = 'The provider flagged this transaction for risk review.'
    elif (attempt.ticket.revision != attempt.ticket_revision + 1 or attempt.ticket.order_id
          or attempt.ticket.cancelled or active_ticket_payment(attempt.ticket, attempt.pk)):
        reason = 'The ticket changed while payment was in progress.'
    else:
        reason = ''
        try:
            with transaction.atomic():
                attempt.save(update_fields=['provider_reference', 'updated_at'])
                cart = CartInput(data=attempt.ticket.cart)
                cart.is_valid(raise_exception=True)
                ticket = save_ticket(attempt.ticket.cashier, {
                    'key': attempt.ticket_id, 'revision': attempt.ticket.revision, 'cart': cart.validated_data,
                    'quote': attempt.quote, 'gateway_attempt': attempt.pk,
                }, checkout=True, gateway_attempt=attempt)
            attempt.ticket = ticket
        except (ValidationError, PermissionDenied, NotFound, SaleBusy) as exc:
            reason = str(exc.detail)[:100]
        except IntegrityError:
            reason = 'The provider reference is already attached to another payment.'
            attempt.provider_reference = ''
    attempt.status = Status.REVIEW if reason else Status.COMPLETED
    attempt.review_reason = reason
    fields = ['status', 'provider_reference', 'provider_method', 'provider_gross_amount', 'provider_net_amount',
              'review_reason', 'updated_at']
    try:
        with transaction.atomic():
            attempt.save(update_fields=fields)
    except IntegrityError:
        attempt.provider_reference = ''
        attempt.review_reason = 'The provider reference is already attached to another payment.'
        attempt.save(update_fields=fields)
    return attempt


def post_gateway_tender(attempt, order, scope, actor):
    if attempt.amount != order.grand_total or attempt.currency != order.currency_id:
        raise ValidationError('The confirmed payment differs from the sale total.')
    account = lock_payment_account(scope, attempt.clearing_account_id, order.warehouse_id)
    payment = SalesPayment.objects.create(sales_order=order, amount=attempt.amount, account=account,
                                          date=order.order_date, method=account.type,
                                          reference=attempt.provider_reference, **audit_fields(actor))
    post_transaction(account, AccountTransaction.Direction.INFLOW, actor, date=order.order_date,
                     amount=attempt.amount, sales_payment=payment)
    receipt_method = 'SSLCommerz'
    if attempt.provider_method:
        receipt_method = f'{receipt_method} · {attempt.provider_method}'
    return [{'method': receipt_method, 'mode': attempt.mode, 'amount': str(attempt.amount), 'reference': attempt.provider_reference,
             'account': account.name}]


def completed_attempt_for_sale(order_id):
    return PaymentAttempt.objects.filter(ticket__order_id=order_id, status=Status.COMPLETED).first()


def require_confirmed_gateway_refund(record, amount):
    attempt = completed_attempt_for_sale(record.sales_order_id)
    if attempt and not GatewayRefund.objects.filter(attempt=attempt, sales_return=record, amount=amount).exists():
        raise ValidationError({'refund': 'Verify the matching gateway refund in Payment Review first.'})


def record_verified_refund(actor, attempt, reference, sales_return_id, statement_amount):
    from sale.models import SalesReturn
    from sale.services.returns import return_refund_amount, returned_quantities

    if not attempt.provider_reference or attempt.status not in (Status.COMPLETED, Status.REVIEW, Status.REFUNDED):
        raise ValidationError('A confirmed provider payment is required.')
    reply = sslcommerz.query_refund(attempt, decrypt_credentials(attempt.credential_snapshot), reference)
    amount = provider_amount(reply.get('refund_amount'))
    if (reply.get('APIConnect') != 'DONE' or reply.get('status') != 'refunded'
            or reply.get('bank_tran_id') != attempt.provider_reference
            or reply.get('refund_ref_id') != reference
            or reply.get('tran_id') != attempt.merchant_reference):
        raise ValidationError('The provider has not confirmed a matching refund.')
    if amount is not None and statement_amount and amount != statement_amount:
        raise ValidationError('The statement amount differs from the provider refund amount.')
    amount = amount or statement_amount
    if not amount:
        raise ValidationError({'statement_amount': 'Enter the refund amount shown on the provider statement.'})
    with transaction.atomic():
        POSTicket.objects.filter(pk=attempt.ticket_id).update(revision=F('revision'))
        attempt = PaymentAttempt.objects.select_for_update().select_related('ticket__order').get(pk=attempt.pk)
        order = attempt.ticket.order
        existing = attempt.refunds.filter(reference=reference).first()
        if existing and existing.sales_return_id == sales_return_id and existing.amount == amount:
            return existing
        if order and attempt.status == Status.COMPLETED:
            record = get_object_or_404(SalesReturn, pk=sales_return_id, sales_order=order, is_completed=False)
            quantities = dict(record.items.values_list('sales_order_item_id', 'quantity'))
            expected = return_refund_amount(order, quantities, returned_quantities(order, exclude_return=record.pk))
            if not quantities or amount != expected:
                raise ValidationError('The confirmed refund differs from the sales return total.')
        elif attempt.status == Status.REVIEW and not sales_return_id and amount == attempt.provider_gross_amount:
            record = None
        else:
            raise ValidationError('Provide the draft sales return, or a full refund for a payment in review.')
        previously_refunded = sum(attempt.refunds.values_list('amount', flat=True), Decimal('0.00'))
        if previously_refunded + amount > (attempt.provider_gross_amount or attempt.amount):
            raise ValidationError('The confirmed refunds exceed the original payment.')
        if record and GatewayRefund.objects.filter(sales_return=record).exists():
            raise ValidationError('The sales return already has a confirmed refund.')
        refund, created = GatewayRefund.objects.get_or_create(
            reference=reference, defaults={
                'attempt': attempt, 'amount': amount, 'sales_return': record, 'confirmed_by': actor.get_username(),
            })
        if not created:
            raise ValidationError('This refund has already been recorded.')
        if record is None:
            attempt.status = Status.REFUNDED
            attempt.save(update_fields=['status', 'updated_at'])
        return refund
