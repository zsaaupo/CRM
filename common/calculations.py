from decimal import Decimal, ROUND_HALF_UP, localcontext


MONEY_PRECISION = Decimal('0.01')


def calculate_order_totals(order, *, items=None):
    """Sum rounded line amounts and add shipping to the grand total."""
    if items is None:
        items = order.items.all() if order.pk else ()
    with localcontext() as context:
        context.prec = 50
        subtotal = tax = Decimal('0.00')
        for item in items:
            net, item_tax, _ = item.calculate_amounts()
            subtotal += net
            tax += item_tax
        tax += order.shipping_vat
        grand_total = (subtotal + tax + order.shipping_net).quantize(MONEY_PRECISION, rounding=ROUND_HALF_UP)
        return subtotal, tax, grand_total


def calculate_line_amounts(line, *, precision=None):
    """Apply VAT to the discounted amount at the document's money precision."""
    with localcontext() as context:
        context.prec = 50
        net = (Decimal(line.quantity) * Decimal(line.unit_price)
               - Decimal(getattr(line, 'total_discount', line.discount_amount)))
        return calculate_tax_amounts(net, line.tax_rate, getattr(line, 'tax_inclusive', False),
                                     line.amount_precision if precision is None else precision)


def calculate_tax_amounts(amount, rate, inclusive, precision):
    with localcontext() as context:
        context.prec = 50
        amount = Decimal(amount).quantize(precision, rounding=ROUND_HALF_UP)
        rate = Decimal(rate)
        divisor = Decimal('100') + rate if inclusive else Decimal('100')
        tax = (amount * rate / divisor).quantize(precision, rounding=ROUND_HALF_UP)
        return (amount - tax, tax, amount) if inclusive else (amount, tax, amount + tax)
