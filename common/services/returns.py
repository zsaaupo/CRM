from collections import defaultdict
from decimal import Decimal

from rest_framework.exceptions import NotFound, ValidationError


def lock_editable_return(records, pk, *, not_found_message, completed_error):
    """Lock an editable return from a scoped queryset inside the caller's transaction."""
    # Keep the guarded write before the read, including on SQLite.
    records.filter(pk=pk, is_completed=False).update(is_completed=False)
    record = records.select_for_update().filter(pk=pk).first()
    if record is None:
        raise NotFound(not_found_message)
    if record.is_completed:
        raise completed_error()
    return record


def sum_returned_quantities(rows):
    """Total return quantities by source line or product ID."""
    returned = defaultdict(Decimal)
    for item_id, quantity in rows:
        returned[item_id] += quantity
    return returned


def validate_stored_return_quantities(rows, expected):
    if dict(rows) != expected:
        raise ValidationError({'items': 'The database could not store the entered return quantities exactly.'})
