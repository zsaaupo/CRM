from django.db.models import Exists, OuterRef
from rest_framework.exceptions import PermissionDenied

from account.permissions import has_role_permissions
from warehouse.scope import all_warehouse_access

from .models import TaxRegistration, TaxWarehouse


POST_DEPOSIT = ('accounting.view_financialaccount', 'accounting.view_accounttransaction', 'tax_management.post_taxdeposit')


def require_permissions(actor, *permissions):
    if not has_role_permissions(actor, permissions):
        raise PermissionDenied('Your role does not have permission to perform this VAT action.')


def registration_scope(scope):
    """Registration-wide totals require access to every mapped warehouse."""
    registrations = TaxRegistration.objects.all()
    if all_warehouse_access(scope):
        return registrations
    locations = TaxWarehouse.objects.filter(registration=OuterRef('pk'))
    return registrations.filter(Exists(locations.filter(warehouse_id=scope.warehouse_id)),
                                ~Exists(locations.exclude(warehouse_id=scope.warehouse_id)))
