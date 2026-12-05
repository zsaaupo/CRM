from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from accounting.models import MAX_AMOUNT, AccountTransaction
from accounting.services import lock_payment_account, post_transaction
from audit_log.services.services import record_activity
from purchase.models import PurchaseOrder
from warehouse.scope import all_warehouse_access, lock_warehouse_scope, scoped_queryset

from ..models import (
    ZERO, InputTaxCredit, PurchaseTaxReceipt, SupplierInvoice, TaxAdjustment, TaxDeposit, TaxDocument, TaxFilingAmendment, TaxPeriod,
    TaxRegistration, TaxRule, TaxWarehouse, WithholdingCertificate,
)
from ..permissions import POST_DEPOSIT, registration_scope, require_permissions
from .posting import audit_fields, open_period, party_snapshot, post_supplier_document
from .pricing import base_amount, registration_for


def lock_registration(registration_id, scope):
    records = registration_scope(scope).filter(pk=registration_id)
    records.update(enabled_from=F('enabled_from'))
    return get_object_or_404(records)


def lock_period(period, scope):
    lock_registration(period.registration_id, scope)
    return get_object_or_404(TaxPeriod.objects.select_for_update(), pk=period.pk)


def require_open(period):
    if period.closed_at:
        raise ValidationError({'period': 'This VAT period has been closed.'})


def document_within(scope):
    return scoped_queryset(TaxDocument.objects.select_related('registration', 'warehouse', 'period'), scope)


@transaction.atomic
def create_record(model, values, actor):
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, f'tax_management.add_{model._meta.model_name}')
    if model in (TaxRegistration, TaxWarehouse) and not all_warehouse_access(scope):
        raise PermissionDenied('Registration and warehouse setup require all-warehouse access.')
    if model in (TaxRule, TaxPeriod, TaxWarehouse):
        registration = lock_registration(values['registration'].pk, scope)
        values['registration'] = registration
    if model is TaxWarehouse and registration.is_enabled:
        raise ValidationError({'registration': 'Warehouse mappings are fixed after activation.'})
    if model is TaxRule:
        version_rule(registration, values, actor)
    if model is TaxPeriod:
        if TaxPeriod.objects.filter(registration=registration, starts_on__lte=values['ends_on'],
                                    ends_on__gte=values['starts_on']).exists():
            raise ValidationError({'starts_on': 'This date range overlaps another period for the registration.'})
    if model in (TaxAdjustment, TaxDeposit, TaxFilingAmendment):
        period = lock_period(values['period'], scope)
        if model is TaxAdjustment:
            require_open(period)
        elif model is TaxFilingAmendment:
            if not period.filed_on or not period.filed_on <= values['filed_on'] <= timezone.localdate():
                raise ValidationError({'filed_on': 'Use a date between the original filing date and today.'})
            if period.filing_reference.casefold() == values['filing_reference'].casefold():
                raise ValidationError({'filing_reference': 'Use the amendment filing reference.'})
        elif not period.starts_on <= values['paid_on'] <= timezone.localdate():
            raise ValidationError({'paid_on': 'Use a payment date between the start of the period and today.'})
    if model is WithholdingCertificate:
        require_permissions(actor, 'tax_management.view_taxdocument')
        document = get_object_or_404(document_within(scope), pk=values['document'].pk, kind=TaxDocument.Kind.PURCHASE)
        withholding = document.snapshot.get('withholding', {})
        if not Decimal(withholding.get(values['kind'], '0')):
            raise ValidationError({'kind': 'No withholding of this type was recorded for the invoice.'})
        if not document.tax_date <= values['issued_on'] <= timezone.localdate():
            raise ValidationError({'issued_on': 'Use a date between the supplier invoice and today.'})
    account = None
    if model is TaxDeposit:
        account = values.pop('account', None)
        if TaxDeposit.objects.filter(period__registration=period.registration, kind=values['kind'],
                                     reference__iexact=values['reference']).exists():
            raise ValidationError({'reference': 'This deposit reference is already recorded.'})
        if account:
            require_permissions(actor, *POST_DEPOSIT)
            if values['amount'] > MAX_AMOUNT:
                raise ValidationError({'amount': 'This deposit exceeds the financial account posting limit.'})
            account = lock_payment_account(scope, account.pk, account.warehouse_id)
            if account.warehouse_id and not period.registration.locations.filter(warehouse_id=account.warehouse_id).exists():
                raise ValidationError({'account': 'Choose an account linked to this registration or a shared account.'})
    try:
        with transaction.atomic():
            record = model.objects.create(**values, **audit_fields(actor))
    except IntegrityError as exc:
        raise ValidationError('Check whether this record or reference already exists.') from exc
    if account:
        post_transaction(account, AccountTransaction.Direction.OUTFLOW, actor, date=record.paid_on,
                         amount=record.amount, tax_deposit=record)
    return record


def version_rule(registration, values, actor):
    start, end = values['effective_from'], values['effective_to']
    if registration.is_enabled and start < timezone.localdate():
        raise ValidationError({'effective_from': 'New rules for an active registration must start today or later.'})
    rules = TaxRule.objects.filter(registration=registration, product=values['product'], direction=values['direction'])
    overlaps = rules.filter(Q(effective_to__isnull=True) | Q(effective_to__gte=start))
    if end:
        overlaps = overlaps.filter(effective_from__lte=end)
    open_rule = rules.filter(effective_from__lt=start, effective_to__isnull=True).first()
    if overlaps.exclude(pk=open_rule.pk if open_rule else None).exists():
        raise ValidationError({'effective_from': 'This date range overlaps an existing rule.'})
    if open_rule:
        snapshots = TaxDocument.objects.filter(registration=registration, tax_date__gte=start).values_list('snapshot', flat=True)
        if any(row['rule'] == open_rule.pk for snapshot in snapshots.iterator() for row in snapshot['rows']):
            raise ValidationError({'effective_from': 'Choose a start date after documents already using the current rule.'})
        open_rule.effective_to = start - timedelta(days=1)
        open_rule.modified_by = actor.get_username()
        open_rule.save(update_fields=['effective_to', 'modified_by', 'updated_at'])


@transaction.atomic
def activate_registration(pk, actor):
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, 'tax_management.activate_taxregistration')
    registration = lock_registration(pk, scope)
    if registration.is_enabled:
        return registration
    if not registration.locations.exists() or not registration.rules.exists():
        raise ValidationError('Add warehouse mappings and VAT rules before activating.')
    open_period(registration, max(registration.enabled_from, timezone.localdate()))
    registration.is_enabled = True
    registration.modified_by = actor.get_username()
    registration.save(update_fields=['is_enabled', 'modified_by', 'updated_at'])
    record_activity(registration, 'activated', actor=actor)
    return registration


@transaction.atomic
def save_supplier_invoice(purchase_id, values, actor):
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, 'purchase.view_purchaseorder')
    orders = scoped_queryset(PurchaseOrder.objects.filter(pk=purchase_id), scope)
    orders.update(is_received=F('is_received'))
    order = get_object_or_404(orders.select_for_update())
    previous = getattr(order, 'supplier_tax_invoice', None)
    action = 'change' if previous else 'add'
    require_permissions(actor, f'tax_management.{action}_supplierinvoice')
    if not order.supplier_id or not order.warehouse_id:
        raise ValidationError({'purchase': 'Choose the supplier and receiving warehouse first.'})
    receipt = getattr(order, 'tax_receipt', None) if order.is_received else None
    if order.is_received and (receipt is None or getattr(order, 'taxdocument', None) is not None):
        raise ValidationError({'purchase': 'This received purchase has no VAT invoice awaiting review.'})
    if receipt and (values['vds'] or values['tds']):
        raise ValidationError({'vds': 'Record withholding before the CRM settles the purchase.'})
    if receipt:
        TaxRegistration.objects.filter(pk=receipt.registration_id).update(enabled_from=F('enabled_from'))
        registration = receipt.registration
    else:
        registration = registration_for(order.warehouse_id, timezone.localdate(), lock=True)
    if not registration:
        raise ValidationError({'purchase': 'This warehouse does not have an active VAT registration.'})
    # An invoice change also requires reauthorization of any existing withholding.
    if values['vds'] or values['tds'] or (previous and (previous.vds or previous.tds)):
        require_permissions(actor, 'tax_management.authorize_supplier_withholding')
        if (values['vds'] or values['tds']) and not values['withholding_reference']:
            raise ValidationError({'withholding_reference': 'Enter the approved withholding basis or reference.'})
    bound_values = {**values, 'supplier_id': order.supplier_id, 'warehouse_id': order.warehouse_id}
    record, _ = SupplierInvoice.objects.update_or_create(purchase=order,
        defaults={**bound_values, 'modified_by': actor.get_username()}, create_defaults={**bound_values, **audit_fields(actor)})
    if receipt:
        snapshot = {**receipt.snapshot, 'party': party_snapshot(order.supplier)}
        rows = snapshot.pop('rows')
        post_supplier_document(order, registration, record, actor, date=receipt.received_on, rows=rows, snapshot=snapshot)
    return record


@transaction.atomic
def verify_credit(document_id, values, actor):
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, 'tax_management.add_inputtaxcredit', 'tax_management.view_taxdocument')
    document = get_object_or_404(document_within(scope), pk=document_id, kind=TaxDocument.Kind.PURCHASE)
    period = lock_period(values['period'], scope)
    require_open(period)
    if period.registration_id != document.registration_id or period.ends_on < document.tax_date:
        raise ValidationError({'period': 'Choose an open period for the same registration on or after the invoice.'})
    if document.adjustments.filter(tax_date__gt=period.ends_on).exists():
        raise ValidationError({'period': 'The claim period must include previously recorded invoice adjustments.'})
    if period.ends_on < document.period.starts_on:
        raise ValidationError({'period': 'Claim VAT in or after the period that recorded this supplier invoice.'})
    returned = document.adjustments.aggregate(total=Sum('base_tax', default=ZERO))['total']
    available = document.base_tax - returned
    if not ZERO <= values['claimed'] <= values['eligible'] <= available:
        raise ValidationError({'eligible': f'Eligible VAT must be between the claim and the available amount ({available}).'})
    if review := InputTaxCredit.objects.filter(document=document).first():
        if review.claimed or not values['claimed']:
            raise ValidationError('This supplier invoice already has a verified credit review.')
        for key, value in values.items():
            setattr(review, key, value)
        review.creditable_base = available
        review.modified_by = actor.get_username()
        review.save(update_fields=['eligible', 'claimed', 'period', 'evidence_reference', 'creditable_base', 'modified_by', 'updated_at'])
        return review
    return InputTaxCredit.objects.create(document=document, **values, creditable_base=available, **audit_fields(actor))


def period_totals(period):
    amounts = dict(period.documents.values('kind').annotate(total=Sum('base_tax')).values_list('kind', 'total'))
    sales = amounts.get(TaxDocument.Kind.SALE, ZERO)
    sales_returns = amounts.get(TaxDocument.Kind.SALE_RETURN, ZERO)
    purchase_vat = amounts.get(TaxDocument.Kind.PURCHASE, ZERO)
    purchase_returns = amounts.get(TaxDocument.Kind.PURCHASE_RETURN, ZERO)
    sales_net = sales_gross = ZERO
    documents = period.documents.filter(kind__in=(TaxDocument.Kind.SALE, TaxDocument.Kind.SALE_RETURN))
    for kind, net, gross, rate in documents.values_list('kind', 'net_amount', 'total', 'exchange_rate').iterator():
        sign = -1 if kind == TaxDocument.Kind.SALE_RETURN else 1
        sales_net += sign * base_amount(net, rate)
        sales_gross += sign * base_amount(gross, rate)
    credits = period.credits.aggregate(eligible=Sum('eligible', default=ZERO), claimed=Sum('claimed', default=ZERO))
    credit_reversals = sum((Decimal(row.get('credit_reversal', '0')) for row in period.documents.filter(
        kind=TaxDocument.Kind.PURCHASE_RETURN,
    ).values_list('snapshot', flat=True).iterator()), ZERO)
    adjustments = dict(period.adjustments.values('direction').annotate(total=Sum('amount')).values_list('direction', 'total'))
    increase = adjustments.get(TaxAdjustment.Direction.INCREASE, ZERO)
    decrease = adjustments.get(TaxAdjustment.Direction.DECREASE, ZERO)
    payable = sales - sales_returns - credits['claimed'] + credit_reversals + increase - decrease - period.opening_credit
    return {
        'Net sales excluding VAT': sales_net, 'Gross sales including VAT': sales_gross,
        'Sales VAT': sales, 'Sales VAT reversed': sales_returns, 'Purchase VAT charged': purchase_vat,
        'Purchase VAT reversed': purchase_returns, 'Eligible input VAT': credits['eligible'],
        'Claimed input VAT': credits['claimed'], 'Input VAT credit reversed': credit_reversals,
        'Increasing adjustments': increase, 'Decreasing adjustments': decrease, 'Opening credit': period.opening_credit,
        'VAT payable': max(payable, ZERO), 'Credit to carry forward': max(-payable, ZERO),
    }


def settlement_totals(period):
    deposits = dict(period.deposits.values('kind').annotate(total=Sum('amount')).values_list('kind', 'total'))
    withheld = {'vds': ZERO, 'tds': ZERO}
    for values in TaxDocument.objects.filter(
        registration=period.registration, kind=TaxDocument.Kind.PURCHASE,
        snapshot__withholding__settled_on__gte=period.starts_on.isoformat(),
        snapshot__withholding__settled_on__lte=period.ends_on.isoformat(),
    ).values_list('snapshot', flat=True).iterator():
        for key in withheld:
            withheld[key] += Decimal(values['withholding'][key])
    pending = PurchaseTaxReceipt.objects.filter(registration=period.registration, purchase__taxdocument__isnull=True,
                                                received_on__range=(period.starts_on, period.ends_on)).count()
    return {
        'VAT deposits': deposits.get(TaxDeposit.Kind.VAT, ZERO), 'VDS withheld': withheld['vds'],
        'TDS withheld': withheld['tds'], 'VDS deposits': deposits.get(TaxDeposit.Kind.VDS, ZERO),
        'TDS deposits': deposits.get(TaxDeposit.Kind.TDS, ZERO), 'Receipts awaiting supplier invoices': pending,
    }


@transaction.atomic
def close_period(period, actor):
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, 'tax_management.close_taxperiod')
    period = lock_period(period, scope)
    if period.closed_at:
        return period
    if period.ends_on >= timezone.localdate():
        raise ValidationError({'period': 'Close the period after its last day.'})
    period.closing_totals = {key: str(value) for key, value in period_totals(period).items()}
    period.closed_at = timezone.now()
    period.modified_by = actor.get_username()
    period.save(update_fields=['closing_totals', 'closed_at', 'modified_by', 'updated_at'])
    record_activity(period, 'closed', actor=actor)
    return period


@transaction.atomic
def file_period(period, values, actor):
    scope = lock_warehouse_scope(actor)
    require_permissions(actor, 'tax_management.file_taxperiod')
    period = lock_period(period, scope)
    if not period.closed_at or period.filing_reference:
        raise ValidationError({'period': 'Filing evidence can be recorded once, after closing the period.'})
    if not period.ends_on <= values['filed_on'] <= timezone.localdate():
        raise ValidationError({'filed_on': 'Use a filing date between the end of the period and today.'})
    period.filing_reference = values['filing_reference']
    period.filed_on = values['filed_on']
    period.modified_by = actor.get_username()
    period.save(update_fields=['filing_reference', 'filed_on', 'modified_by', 'updated_at'])
    record_activity(period, 'filed', actor=actor)
    return period
