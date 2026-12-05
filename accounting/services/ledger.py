"""Ledger queries, balance calculations, and transaction posting."""

from decimal import ROUND_HALF_UP, localcontext

from django.db.models import DecimalField, Exists, F, OuterRef, Prefetch, Subquery
from django.db.models.functions import Coalesce
from rest_framework.exceptions import ValidationError

from sale.models import GiftCardTransaction, MONEY_PRECISION

from ..models import MAX_AMOUNT, ZERO, AccountTransaction, Income


# Account balances and payment totals

def accounts_with_balances(queryset):
    balances = AccountTransaction.objects.filter(account_id=OuterRef('pk')).values('balance_after')[:1]
    return queryset.annotate(balance=Coalesce(Subquery(balances), F('opening_balance'), output_field=DecimalField(
        max_digits=15, decimal_places=4,
    )))


def paid_amount(record):
    income = isinstance(record, Income)
    if hasattr(record, 'ledger_payments'):
        postings = ((entry.direction, entry.amount) for payment in record.ledger_payments for entry in payment.ledger_rows)
    else:
        source = 'income_payment__income' if income else 'expense_payment__expense'
        postings = AccountTransaction.objects.filter(**{source: record}).order_by().values_list(
            'direction', 'amount',
        ).iterator()
    paid_direction = AccountTransaction.Direction.INFLOW if income else AccountTransaction.Direction.OUTFLOW
    return sum((amount if direction == paid_direction else -amount for direction, amount in postings), ZERO)


def income_expense_queryset(model, payment_model):
    key = model._meta.model_name
    payments = payment_model.objects.only(f'{key}_id').prefetch_related(Prefetch(
        'transactions', queryset=AccountTransaction.objects.only(f'{key}_payment_id', 'direction', 'amount'),
        to_attr='ledger_rows',
    ))
    return model.objects.select_related('category', 'warehouse', 'payment_account').annotate(
        has_payment_history=Exists(payment_model.objects.filter(**{f'{key}_id': OuterRef('pk')})),
    ).prefetch_related(Prefetch('payments', queryset=payments, to_attr='ledger_payments'))


def income_expense_total(queryset):
    amounts = queryset.prefetch_related(None).order_by().values_list('amount', flat=True).iterator()
    return sum(amounts, ZERO)


def income_expense_payment_summary(record):
    paid = paid_amount(record)
    outstanding = record.amount - paid
    status = 'Paid' if not outstanding else 'Partially paid' if paid else 'Unpaid'
    return paid, outstanding, status


def sale_total_in_base_currency(record):
    with localcontext() as context:
        context.prec = 50
        return (record.grand_total * record.exchange_rate).quantize(MONEY_PRECISION, rounding=ROUND_HALF_UP)


def sales_payment_totals(sales_order):
    with localcontext() as context:
        context.prec = 50
        total = sale_total_in_base_currency(sales_order)
        postings = AccountTransaction.objects.filter(sales_payment__sales_order=sales_order)
        paid = refunded = ZERO
        for direction, amount in postings.order_by().values_list('direction', 'amount').iterator():
            if direction == AccountTransaction.Direction.INFLOW:
                paid += amount
            else:
                refunded += amount
        for kind, amount in GiftCardTransaction.objects.filter(sale=sales_order).values_list('kind', 'amount'):
            if kind == 'redeem':
                paid += amount
            elif kind == 'refund':
                refunded += amount
        return total, paid, refunded


# Date-range ledger

def build_account_ledger(account, start_date, end_date):
    entries = account.transactions.all()
    inflow = AccountTransaction.Direction.INFLOW
    opening = account.opening_balance
    prior = entries.filter(date__lt=start_date).order_by().values_list('direction', 'amount')
    for direction, amount in prior.iterator():
        opening += amount if direction == inflow else -amount

    rows = list(entries.filter(date__range=(start_date, end_date)).select_related(
        'transfer', 'expense_payment', 'income_payment', 'sales_payment', 'purchase_payment', 'chalan_payment', 'tax_deposit',
    ).order_by('date', 'pk'))
    total_in = total_out = ZERO
    for row in rows:
        if row.direction == inflow:
            total_in += row.amount
        else:
            total_out += row.amount
        row.running_balance = opening + total_in - total_out

    return rows, {
        'opening_balance': opening,
        'total_inflow': total_in,
        'total_outflow': total_out,
        'closing_balance': opening + total_in - total_out,
    }


# Transaction posting

def audit_fields(actor):
    username = actor.get_username()
    return {'create_by': username, 'modified_by': username}


def post_transaction(account, direction, actor, *, date, amount, transfer=None, expense_payment=None, income_payment=None,
                     sales_payment=None, purchase_payment=None, chalan_payment=None, tax_deposit=None):
    if sales_payment:
        expected_direction = (AccountTransaction.Direction.OUTFLOW if sales_payment.sales_return_id
                              else AccountTransaction.Direction.INFLOW)
        if direction != expected_direction:
            raise ValidationError({'direction': 'The transaction direction must match its sale payment or refund.'})
    if purchase_payment:
        expected_direction = (AccountTransaction.Direction.INFLOW if purchase_payment.purchase_return_id
                              else AccountTransaction.Direction.OUTFLOW)
        if direction != expected_direction:
            raise ValidationError({'direction': 'The transaction direction must match its purchase payment or refund.'})
    last_balance = account.transactions.values_list('balance_after', flat=True).first()
    balance = account.opening_balance if last_balance is None else last_balance
    balance += amount if direction == AccountTransaction.Direction.INFLOW else -amount
    if balance < ZERO:
        raise ValidationError({'amount': 'The account has insufficient funds.'})
    if balance > MAX_AMOUNT:
        raise ValidationError({'amount': 'The resulting account balance is too large.'})
    return AccountTransaction.objects.create(
        account=account, direction=direction, date=date, amount=amount, balance_after=balance,
        transfer=transfer, expense_payment=expense_payment, income_payment=income_payment, sales_payment=sales_payment,
        purchase_payment=purchase_payment, chalan_payment=chalan_payment, tax_deposit=tax_deposit, **audit_fields(actor),
    )
