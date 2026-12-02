from calendar import monthrange
from decimal import Decimal, localcontext

from django.db.models import Sum
from django.utils import timezone

from ..models import RewardAward, RewardPolicy, RewardReversal


def earned_points(basis, rate, minimum):
    return basis // rate if basis >= minimum else Decimal(0)


def expiry_date(today, months):
    year, month = divmod(today.year * 12 + today.month - 1 + months, 12)
    return today.replace(year=year, month=month + 1, day=min(today.day, monthrange(year, month + 1)[1]))


def award_rewards(order, lines):
    if not order.customer_id:
        return
    policy = RewardPolicy.objects.filter(pk=1, is_active=True).first()
    if policy is None:
        return
    with localcontext() as context:
        context.prec = 60
        basis = (sum((line.net_amount for line in lines), Decimal(0)) * order.exchange_rate).quantize(Decimal('.00000001'))
        points = earned_points(basis, policy.amount_per_point, policy.minimum_sale_amount)
        if points > 0:
            RewardAward.objects.get_or_create(sale=order, defaults={
                'basis': basis, 'points': points, 'amount_per_point': policy.amount_per_point,
                'minimum_sale_amount': policy.minimum_sale_amount,
                'expires_on': expiry_date(timezone.localdate(order.fulfilled_at), policy.expiry_months),
            })


def reverse_rewards(record, order, quantities, previous):
    award = RewardAward.objects.filter(sale=order).first()
    if award is None:
        return
    with localcontext() as context:
        context.prec = 60
        remaining = sum((
            line.net_amount * (line.quantity - previous.get(line.pk, 0) - quantities.get(line.pk, 0)) / line.quantity
            for line in order.items.all()
        ), Decimal(0))
        basis = (remaining * order.exchange_rate).quantize(Decimal('.00000001'))
        allowed = earned_points(basis, award.amount_per_point, award.minimum_sale_amount)
        reversed_points = award.reversals.aggregate(points=Sum('points', default=0))['points']
        points = award.points - allowed - reversed_points
        if points > 0:
            RewardReversal.objects.get_or_create(sales_return=record, defaults={'award': award, 'points': points})
