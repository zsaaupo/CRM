from django.db import OperationalError


def is_lock_or_deadlock(exc):
    message = str(exc).lower()
    return 'locked' in message or 'deadlock' in message


def is_operational_lock_error(exc):
    return isinstance(exc, OperationalError) and is_lock_or_deadlock(exc)
