from decimal import Decimal, ROUND_HALF_UP, localcontext


def calculate_order_totals(order, *, items=None):
    """Sum rounded line amounts and add shipping to the grand total."""
    if items is None:
        items = order.items.all() if order.pk else ()
    with localcontext() as context:
        context.prec = 50
        subtotal = tax = Decimal('0.0000')
        for item in items:
            net, item_tax, _ = item.calculate_amounts()
            subtotal += net
            tax += item_tax
        return subtotal, tax, subtotal + tax + Decimal(order.shipping_cost)


def calculate_line_amounts(line, *, precision=None):
    """Round the net amount before using it to calculate tax."""
    with localcontext() as context:
        context.prec = 50
        net = (Decimal(line.quantity) * Decimal(line.unit_price)
               - Decimal(getattr(line, 'total_discount', line.discount_amount)))
        if precision is None:
            precision = line.amount_precision
        net = net.quantize(precision, rounding=ROUND_HALF_UP)
        tax = (net * Decimal(line.tax_rate) / Decimal('100')).quantize(precision, rounding=ROUND_HALF_UP)
        return net, tax, net + tax
