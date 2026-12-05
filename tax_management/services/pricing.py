from decimal import ROUND_HALF_UP, localcontext

from django.db.models import F, Q
from rest_framework.exceptions import ValidationError

from common.calculations import calculate_tax_amounts

from ..models import MONEY, TaxRegistration, TaxRule, TaxWarehouse


def registration_for(warehouse_id, date, *, lock=False):
    registration_id = TaxWarehouse.objects.filter(warehouse_id=warehouse_id).values_list('registration_id', flat=True).first()
    if registration_id is None:
        return None
    records = TaxRegistration.objects.filter(pk=registration_id)
    if lock:
        # Make the lock effective on both SQLite and row-locking databases.
        records.update(enabled_from=F('enabled_from'))
    return records.filter(is_enabled=True, enabled_from__lte=date).first()


def resolve_rules(registration, direction, date, product_ids, shipping):
    targets = Q(product_id__in=product_ids)
    if shipping:
        targets |= Q(product__isnull=True)
    rules = {}
    for rule in TaxRule.objects.filter(registration=registration, direction=direction,
                                       effective_from__lte=date).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=date), targets,
    ):
        if rule.product_id in rules:
            raise ValidationError({'tax': 'Overlapping VAT rules apply. Ask finance to review the rules.'})
        rules[rule.product_id] = rule
    return rules


def apply_line_rule(line, rules):
    rule = rules.get(line.product_id)
    if rule is None:
        raise ValidationError({'items': f'Line {line.line_number} needs an effective VAT rule.'})
    line.tax_rate = rule.rate
    line.tax_inclusive = rule.inclusive
    return rule


def calculate_shipping(amount, rules, precision=MONEY):
    if not amount:
        return amount, amount, amount
    rule = rules.get(None)
    if rule is None:
        raise ValidationError({'shipping_cost': 'The shipping charge needs an effective VAT rule.'})
    return calculate_tax_amounts(amount, rule.rate, rule.inclusive, precision)


def apply_order_rules(order, items, *, registration, direction, date, precision=MONEY):
    rules = resolve_rules(registration, direction, date, {line.product_id for line in items}, order.shipping_cost)
    for line in items:
        apply_line_rule(line, rules)
    _, order.shipping_vat, _ = calculate_shipping(order.shipping_cost, rules, precision)
    order.shipping_vat_included = bool(order.shipping_cost and rules[None].inclusive)
    return rules


def save_order_pricing(order, items):
    order.save(update_fields=['shipping_vat', 'shipping_vat_included'])
    order.items.model.objects.bulk_update(items, ['tax_rate', 'tax_inclusive'])


def base_amount(amount, rate):
    with localcontext() as context:
        context.prec = 50
        return (amount * rate).quantize(MONEY, rounding=ROUND_HALF_UP)
