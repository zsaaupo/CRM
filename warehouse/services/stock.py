from django.db.models import F
from rest_framework.exceptions import ValidationError

from ..models import Stock


def decrement_stock_if_available(stock_id, quantity, *, username, now):
    """Deduct from the stored balance only if the full quantity is available."""
    return Stock.objects.filter(pk=stock_id, quantity__gte=quantity).update(
        quantity=F('quantity') - quantity, updated_at=now, modified_by=username,
    )


def verify_stored_stock_quantity(stock, expected, *, message):
    stock.refresh_from_db(fields=['quantity'])
    if stock.quantity != expected:
        raise ValidationError({'quantity': message})
