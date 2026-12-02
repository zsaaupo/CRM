from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, localcontext

from django.db.models import Q

from ..models import Discount, SalesOrderItem


PROMOTION_FIELDS = ('discount_rule', 'promotion_amount', 'promotion_basis')


def apply_promotions(lines, *, customer_id, sale_date, exchange_rate):
    rules = []
    if customer_id and lines:
        rules = list(Discount.objects.filter(
            is_active=True, starts_on__lte=sale_date, ends_on__gte=sale_date,
            plans__is_active=True, plans__customers__pk=customer_id,
            plans__customers__is_active=True, plans__customers__is_customer=True, plans__customers__is_deleted=False,
        ).filter(Q(all_products=True) | Q(products__pk__in=[line.product_id for line in lines]))
                     .distinct().order_by('pk').prefetch_related('products'))
    scopes = {rule.pk: {product.pk for product in rule.products.all()} for rule in rules if not rule.all_products}
    changed = []
    with localcontext() as context:
        context.prec = 50
        for line in lines:
            if not rules and not line.discount_rule_id:
                continue
            basis = max(Decimal(0), line.quantity * line.unit_price - line.discount_amount)
            ceiling = basis
            if line.pos_line:
                floor = (line.product.minimum_sale_price or Decimal(0)) * line.quantity
                ceiling = max(Decimal(0), basis - floor)
            maximum = ceiling.quantize(line.amount_precision, rounding=ROUND_DOWN)
            best, rule_id = Decimal(0), None
            for rule in rules:
                if (sale_date.weekday() not in rule.weekdays
                        or line.quantity < rule.minimum_quantity
                        or (rule.maximum_quantity is not None and line.quantity > rule.maximum_quantity)
                        or (not rule.all_products and line.product_id not in scopes[rule.pk])):
                    continue
                amount = (basis * rule.value / 100 if rule.kind == Discount.Kind.PERCENT
                          else rule.value / exchange_rate)
                amount = min(maximum, amount.quantize(line.amount_precision, rounding=ROUND_HALF_UP))
                if amount > best:
                    best, rule_id = amount, rule.pk
            snapshot = basis.quantize(Decimal('.0001'), rounding=ROUND_HALF_UP) if rule_id else Decimal(0)
            if (line.discount_rule_id, line.promotion_amount, line.promotion_basis) != (rule_id, best, snapshot):
                line.discount_rule_id, line.promotion_amount, line.promotion_basis = rule_id, best, snapshot
                changed.append(line)
    return changed


def reprice_order_discounts(order, lines=None):
    lines = list(order.items.all()) if lines is None else lines
    changed = apply_promotions(
        [line for line in lines if not line.pos_line], customer_id=order.customer_id,
        sale_date=order.order_date, exchange_rate=order.exchange_rate,
    )
    if changed:
        SalesOrderItem.objects.bulk_update(changed, PROMOTION_FIELDS)
