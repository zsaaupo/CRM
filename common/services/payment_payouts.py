"""Match provider payout batches to existing clearing-account postings."""
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from accounting.models import AccountTransaction, AccountTransfer
from accounting.services.services import lock_rows, transfer_queryset
from common.models import GatewayPayout, PaymentAttempt
from warehouse.scope import lock_warehouse_scope, scoped_queryset


@transaction.atomic
def reconcile_payout(actor, data):
    scope = lock_warehouse_scope(actor)
    transfer = get_object_or_404(lock_rows(transfer_queryset(
        AccountTransfer.objects.filter(pk=data['transfer']), scope)))
    attempts = scoped_queryset(PaymentAttempt.objects.filter(pk__in=data['attempts']), scope, 'ticket__warehouse_id')
    attempts.update(status=F('status'))
    payments = list(attempts.select_for_update().order_by('pk'))
    if len(payments) != len(data['attempts']):
        raise ValidationError('Choose payments within your warehouse access.')
    reference = data['reference']
    fee_id = data['fee_transaction']
    existing = GatewayPayout.objects.filter(transfer=transfer).first()
    if existing:
        if (existing.reference == reference and existing.fee_transaction_id == fee_id
                and all(payment.payout_id == existing.pk for payment in payments)
                and existing.attempts.count() == len(payments)):
            return existing
        raise ValidationError('This transfer already matches another payout.')
    if any(p.payout_id or p.status != PaymentAttempt.Status.COMPLETED or p.provider_net_amount is None
           or p.clearing_account_id != transfer.source_account_id for p in payments):
        raise ValidationError('Select completed, unmatched payments from the transfer’s clearing account.')
    if len({(p.gateway_id, p.mode, p.currency) for p in payments}) != 1:
        raise ValidationError('Choose payments from a single provider, mode and currency.')
    net = sum((p.provider_net_amount for p in payments), Decimal('0.00'))
    gross = sum((p.amount for p in payments), Decimal('0.00'))
    if net > gross or transfer.amount != net or transfer.reference != reference:
        raise ValidationError('The transfer reference and amount must match the payout and its combined net amount.')
    if transfer.transactions.filter(direction=AccountTransaction.Direction.INFLOW,
                                    account_id=transfer.destination_account_id, amount=net).count() != 1:
        raise ValidationError('Choose a posted payout transfer.')
    fee = None
    if gross > net:
        fee = lock_rows(AccountTransaction.objects.filter(
            pk=fee_id, account_id=transfer.source_account_id, direction=AccountTransaction.Direction.OUTFLOW,
            expense_payment__isnull=False, amount=gross - net,
        )).first()
        if fee is None or GatewayPayout.objects.filter(fee_transaction=fee).exists():
            raise ValidationError('Choose an unused clearing-account expense transaction for the combined gateway fees.')
    elif fee_id:
        raise ValidationError('This payout has no gateway fees to match.')
    payout = GatewayPayout.objects.create(reference=reference, transfer=transfer, fee_transaction=fee,
                                         recorded_by=actor.get_username())
    attempts.update(payout=payout)
    return payout
