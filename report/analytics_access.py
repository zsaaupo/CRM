from functools import cached_property

from django.db.models import Q
from rest_framework.exceptions import PermissionDenied

from accounting.services import (
    CHALAN_PAYMENT_VIEW, INCOME_PAYMENT_VIEW, PAYMENT_VIEW, PURCHASE_PAYMENT_VIEW, SALES_PAYMENT_VIEW, STATEMENT_VIEW,
)
from accounting.services.reports import SOURCES
from warehouse.scope import all_warehouse_access, warehouse_scope

from .analytics_catalog import PURCHASE_VIEW, SALES_VIEW


PAYMENT_SOURCES = (
    ('sale', SALES_PAYMENT_VIEW, 'sales_payment__sales_order__warehouse_id'),
    ('sales_refund', SALES_PAYMENT_VIEW, 'sales_payment__sales_order__warehouse_id'),
    ('purchase', PURCHASE_PAYMENT_VIEW, 'purchase_payment__purchase_order__warehouse_id'),
    ('purchase_refund', PURCHASE_PAYMENT_VIEW, 'purchase_payment__purchase_order__warehouse_id'),
    ('chalan', CHALAN_PAYMENT_VIEW, 'chalan_payment__chalan__warehouse_id'),
    ('expense', PAYMENT_VIEW, 'expense_payment__expense__warehouse_id'),
    ('income', INCOME_PAYMENT_VIEW, 'income_payment__income__warehouse_id'),
)


class ReportAccess:
    def __init__(self, user):
        self.user = user

    @cached_property
    def scoped(self):
        try:
            self.scope = warehouse_scope(self.user)
        except PermissionDenied:
            return False
        return True

    @cached_property
    def role_grants(self):
        return {
            f'{app}.{code}' for app, code in self.scope.role.permissions.values_list(
                'content_type__app_label', 'codename',
            )
        }

    def has(self, permissions):
        return self.scoped and (self.user.is_superuser or self.role_grants.issuperset(permissions))

    @cached_property
    def payment_sources(self):
        if not self.has(STATEMENT_VIEW):
            return ()
        return tuple((key, lookup) for key, permissions, lookup in PAYMENT_SOURCES if self.has(permissions))

    def payment_filter(self):
        allowed = Q(pk__in=[])
        for key, lookup in self.payment_sources:
            source = SOURCES[key][1]
            if not all_warehouse_access(self.scope):
                source &= Q(**{lookup: self.scope.warehouse_id})
            allowed |= source
        return allowed

    def can_open(self, spec):
        if not spec.scoped:
            return self.user.is_authenticated and self.user.is_active and self.user.has_perms(spec.permissions)
        if spec.builder == 'summary':
            return self.has(SALES_VIEW) or self.has(PURCHASE_VIEW) or bool(self.payment_sources)
        if spec.builder == 'payments':
            return bool(self.payment_sources)
        return self.has(spec.permissions)
