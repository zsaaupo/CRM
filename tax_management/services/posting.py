from decimal import Decimal, ROUND_HALF_UP, localcontext

from django.db.models import F, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from audit_log.services.services import record_activity

from ..models import MONEY, ZERO, PurchaseTaxReceipt, TaxDirection, TaxDocument, TaxPeriod, TaxRegistration, TaxSequence
from .pricing import apply_order_rules, base_amount, registration_for, save_order_pricing


def audit_fields(actor):
    username = actor.get_username()
    return {'create_by': username, 'modified_by': username}


def open_period(registration, date, *, lock=True):
    queryset = TaxPeriod.objects.select_for_update() if lock else TaxPeriod.objects.all()
    period = queryset.filter(
        registration=registration, starts_on__lte=date, ends_on__gte=date,
    ).first()
    if period is None or period.closed_at:
        raise ValidationError({'tax_date': 'An open VAT period is required for this date.'})
    return period


def next_number(registration, date, kind):
    # The registration write lock serializes numbering and period closing.
    fiscal_year = date.year if date.month >= 7 else date.year - 1
    sequence, _ = TaxSequence.objects.get_or_create(registration=registration, fiscal_year=fiscal_year, kind=kind)
    sequence.last_number += 1
    sequence.save(update_fields=['last_number'])
    prefix = {TaxDocument.Kind.SALE: 'VAT', TaxDocument.Kind.PURCHASE: 'PIN',
              TaxDocument.Kind.SALE_RETURN: 'VCN', TaxDocument.Kind.PURCHASE_RETURN: 'PAD'}[kind]
    return f'{prefix}-{fiscal_year}-{sequence.last_number:07d}'


def party_snapshot(party):
    if party is None:
        return {'name': 'Walk-in customer', 'bin': '', 'address': ''}
    return {'name': party.name, 'bin': party.bin_number, 'address': party.address}


def snapshot_row(rule, *, line=None, amounts):
    net, tax, total = amounts
    return {
        'line_id': line.pk if line else None, 'name': (line.description or line.product.name) if line else 'Shipping',
        'sku': line.product.sku if line else '', 'unit': str(line.unit) if line else '',
        'quantity': str(line.quantity) if line else '1', 'unit_price': str(line.unit_price) if line else '',
        'discount': str(getattr(line, 'total_discount', line.discount_amount)) if line else '0',
        'rate': str(rule.rate), 'inclusive': rule.inclusive, 'classification': rule.classification,
        'classification_code': rule.classification_code, 'legal_reference': rule.legal_reference, 'rule': rule.pk,
        'net': str(net), 'tax': str(tax), 'total': str(total),
    }


def write_document(*, registration, period, warehouse_id, date, kind, source_number, rows, actor, snapshot, **source):
    with localcontext() as context:
        context.prec = 50
        net, tax, total = (sum((Decimal(row[key]) for row in rows), ZERO) for key in ('net', 'tax', 'total'))
        if any(abs(amount) >= Decimal('1e18') for amount in (net, tax, total)):
            raise ValidationError({'tax': 'VAT document exceeds the supported amount.'})
        base_tax = sum((Decimal(row['base_tax']) for row in rows), ZERO)
        if abs(base_tax) >= Decimal('1e18'):
            raise ValidationError({'tax': 'Base-currency VAT exceeds the supported amount.'})
    document = TaxDocument.objects.create(
        registration=registration, period=period, warehouse_id=warehouse_id, tax_date=date,
        kind=kind, source_number=source_number, number=next_number(registration, date, kind),
        net_amount=net, tax_amount=tax, total=total, base_tax=base_tax,
        snapshot={**snapshot, 'rows': rows}, **source, **audit_fields(actor),
    )
    record_activity(document, 'posted', actor=actor)
    return document


def post_order(order, items, actor, *, date, source, precision=MONEY):
    """Post through the transaction that finalizes the commercial record."""
    registration = registration_for(order.warehouse_id, date, lock=True)
    if registration is None:
        return None
    is_purchase = source == 'purchase'
    direction = TaxDirection.PURCHASE if is_purchase else TaxDirection.SALE
    party = order.supplier if is_purchase else order.customer
    invoice = getattr(order, 'supplier_tax_invoice', None) if is_purchase else None
    if is_purchase and not party:
        raise ValidationError({'supplier': 'Choose the supplier for this VAT-managed purchase.'})
    rule_date = invoice.invoice_date if invoice else date
    rules = apply_order_rules(order, items, registration=registration, direction=direction, date=rule_date, precision=precision)
    rows = [snapshot_row(rules[line.product_id], line=line, amounts=line.calculate_amounts()) for line in items]
    if order.shipping_cost:
        rows.append(snapshot_row(rules[None], amounts=(order.shipping_net, order.shipping_vat,
                                                        order.shipping_net + order.shipping_vat)))
    running_tax = rounded_tax = ZERO
    with localcontext() as context:
        context.prec = 50
        for row in rows:
            running_tax += Decimal(row['tax'])
            converted = base_amount(running_tax, order.exchange_rate)
            row['base_tax'] = str(converted - rounded_tax)
            rounded_tax = converted
    save_order_pricing(order, items)
    snapshot = {
        'company': {'name': registration.name, 'bin': registration.bin_number, 'address': registration.address},
        'party': party_snapshot(party), 'warehouse': order.warehouse.name,
    }
    if is_purchase:
        if invoice:
            return post_supplier_document(order, registration, invoice, actor, date=date, rows=rows, snapshot=snapshot)
        PurchaseTaxReceipt.objects.create(purchase=order, registration=registration, warehouse_id=order.warehouse_id,
                                          received_on=date, snapshot={**snapshot, 'rows': rows}, **audit_fields(actor))
        return None
    return write_document(
        registration=registration, period=open_period(registration, date), warehouse_id=order.warehouse_id, date=date,
        kind=TaxDocument.Kind.SALE,
        source_number=order.chalan_number if source == 'chalan' else order.order_number, rows=rows, actor=actor,
        snapshot=snapshot, party=party,
        currency=order.currency_id, exchange_rate=order.exchange_rate, **{source: order},
    )


def post_supplier_document(order, registration, invoice, actor, *, date, rows, snapshot):
    if (invoice.supplier_id, invoice.warehouse_id) != (order.supplier_id, order.warehouse_id):
        raise ValidationError({'supplier_invoice': 'Review the invoice after changing its supplier or warehouse.'})
    if invoice.tax_amount and not snapshot['party']['bin']:
        raise ValidationError({'supplier': 'A supplier BIN is required for an invoice that charges VAT.'})
    if not registration.enabled_from <= invoice.invoice_date <= timezone.localdate():
        raise ValidationError({'invoice_date': 'The invoice must fall within the active VAT dates.'})
    if TaxDocument.objects.filter(registration=registration, party_id=order.supplier_id,
                                  supplier_invoice__iexact=invoice.number).exists():
        raise ValidationError({'number': 'This supplier invoice is already registered.'})
    with localcontext() as context:
        context.prec = 50
        tax, gross = (sum((Decimal(row[key]) for row in rows), ZERO) for key in ('tax', 'total'))
        if (invoice.tax_amount, invoice.total) != (tax, gross):
            raise ValidationError({'supplier_invoice': 'The supplier invoice must match the calculated VAT and gross total.'})
        if invoice.vds + invoice.tds > base_amount(gross, order.exchange_rate):
            raise ValidationError({'withholding': 'VDS and TDS exceed the gross supplier settlement.'})
    if invoice.vds or invoice.tds:
        open_period(registration, date)
    record_on = invoice.record_on or invoice.invoice_date
    if not invoice.invoice_date <= record_on <= timezone.localdate():
        raise ValidationError({'record_on': 'Use a recording date between the supplier invoice date and today.'})
    period = open_period(registration, record_on)
    withholding = {'vds': str(invoice.vds), 'tds': str(invoice.tds), 'reference': invoice.withholding_reference,
                   'settled_on': date.isoformat()}
    return write_document(
        registration=registration, period=period, warehouse_id=order.warehouse_id, date=invoice.invoice_date,
        kind=TaxDocument.Kind.PURCHASE, source_number=order.order_number, rows=rows, actor=actor,
        snapshot={**snapshot, 'supplier_evidence': invoice.evidence_reference, 'withholding': withholding,
                  'recorded_on': record_on.isoformat()},
        party_id=order.supplier_id, supplier_invoice=invoice.number, purchase=order,
        currency=order.currency_id, exchange_rate=order.exchange_rate,
    )


def post_return(record, order, quantities, previous, actor, *, date, source, precision=MONEY):
    original = TaxDocument.objects.filter(**{source: order}).first()
    if original is None:
        if source == 'purchase' and PurchaseTaxReceipt.objects.filter(purchase=order).exists():
            raise ValidationError({'purchase_order': 'Record the supplier invoice before completing the VAT return adjustment.'})
        return None
    # The original registration continues to own adjustments after warehouse reassignment.
    TaxRegistration.objects.filter(pk=original.registration_id).update(enabled_from=F('enabled_from'))
    if not original.tax_date <= date <= timezone.localdate():
        raise ValidationError({'return_date': 'Use a date between the original VAT invoice and today.'})
    period = open_period(original.registration, date)
    rows = []
    with localcontext() as context:
        context.prec = 50
        for snapshot in original.snapshot['rows']:
            line_id = snapshot['line_id']
            if line_id not in quantities:
                continue
            before = previous.get(line_id, ZERO)
            after = before + quantities[line_id]
            full_quantity = Decimal(snapshot['quantity'])
            row = {**snapshot, 'quantity': str(quantities[line_id])}
            for key, quantum in (('total', precision), ('tax', precision), ('base_tax', MONEY)):
                rate = Decimal(snapshot[key]) / full_quantity
                start = (rate * before).quantize(quantum, rounding=ROUND_HALF_UP)
                end = (rate * after).quantize(quantum, rounding=ROUND_HALF_UP)
                row[key] = str(end - start)
            row['net'] = str(Decimal(row['total']) - Decimal(row['tax']))
            rows.append(row)
    is_purchase = source == 'purchase'
    snapshot = {key: original.snapshot[key] for key in ('company', 'party', 'warehouse')}
    credit = getattr(original, 'credit', None) if is_purchase else None
    if credit and credit.claimed:
        if date < credit.period.starts_on:
            raise ValidationError({'return_date': 'Use a VAT adjustment date in or after the credit claim period.'})
        adjusted = original.adjustments.aggregate(total=Sum('base_tax', default=ZERO))['total']
        reversed_before_credit = original.base_tax - credit.creditable_base
        before = max(adjusted - reversed_before_credit, ZERO)
        after = before + sum((Decimal(row['base_tax']) for row in rows), ZERO)
        ratio = credit.claimed / credit.creditable_base
        snapshot['credit_reversal'] = str(base_amount(after, ratio) - base_amount(before, ratio))
    return write_document(
        registration=original.registration, period=period, warehouse_id=original.warehouse_id, date=date,
        kind=TaxDocument.Kind.PURCHASE_RETURN if is_purchase else TaxDocument.Kind.SALE_RETURN,
        source_number=record.return_number, rows=rows, actor=actor, original=original, party=original.party,
        snapshot=snapshot,
        currency=original.currency, exchange_rate=original.exchange_rate,
        **{'purchase_return' if is_purchase else 'sale_return': record},
    )
