from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from common.models import TradeStatus
from inventory.models import Currency
from purchase.models import PurchaseOrder, PurchaseReturn
from purchase.services import returns as purchase_returns
from sale.models import SalesOrder, SalesReturn
from sale.services import returns as sale_returns
from warehouse.models import WareHouse
from warehouse.scope import lock_warehouse_scope
from warehouse.tests.helpers import assign_warehouse_role


class ReturnLockingTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='return-lock-user')
        self.warehouse = WareHouse.objects.create(name='Return warehouse', address='Main', phone='1')
        self.access = assign_warehouse_role(self.user, warehouse=self.warehouse)
        self.access.role.permissions.add(*Permission.objects.filter(
            codename__in=('change_purchasereturn', 'change_salesreturn'),
        ))
        Currency.objects.get_or_create(code='BDT', defaults={'name': 'Taka', 'exchange_rate': 1})
        TradeStatus.objects.get_or_create(code='draft', defaults={'name': 'Draft'})
        purchase = PurchaseOrder.objects.create(currency_id='BDT', exchange_rate=1, warehouse=self.warehouse,
                                                is_received=True)
        sale = SalesOrder.objects.create(currency_id='BDT', exchange_rate=1, warehouse=self.warehouse,
                                         is_completed=True)
        self.cases = (
            (purchase_returns, PurchaseReturn.objects.create(purchase_order=purchase), 'Purchase return not found.'),
            (sale_returns, SalesReturn.objects.create(sales_order=sale), 'Sales return not found.'),
        )

    def test_locks_drafts_and_refuses_completed_returns(self):
        for service, record, _ in self.cases:
            with self.subTest(model=type(record).__name__):
                with transaction.atomic():
                    self.assertEqual(service.lock_return(record.pk, self.user), record)

                completed_at = timezone.now()
                type(record).objects.filter(pk=record.pk).update(is_completed=True, completed_at=completed_at)
                with self.assertRaises(service.ReturnCompleted), transaction.atomic():
                    service.lock_return(record.pk, self.user)
                record.refresh_from_db()
                self.assertTrue(record.is_completed)
                self.assertEqual(record.completed_at, completed_at)

    def test_out_of_scope_returns_use_the_same_error_as_missing_returns(self):
        self.access.warehouse = WareHouse.objects.create(name='Other return warehouse', address='Other', phone='2')
        self.access.save(update_fields=['warehouse'])
        for service, record, message in self.cases:
            for pk in (record.pk, 0):
                with self.subTest(model=type(record).__name__, pk=pk):
                    with self.assertRaises(NotFound) as caught, transaction.atomic():
                        service.lock_return(pk, self.user)
                    self.assertEqual(str(caught.exception.detail), message)

    def test_edit_and_completion_check_permissions_after_locking_scope(self):
        def revoke_permission_after_lock(actor):
            scope = lock_warehouse_scope(actor)
            self.access.role.permissions.clear()
            return scope

        for service, record, _ in self.cases:
            with self.subTest(model=type(record).__name__):
                with patch.object(service, 'lock_warehouse_scope', side_effect=revoke_permission_after_lock):
                    with self.assertRaises(PermissionDenied), transaction.atomic():
                        service.lock_return(record.pk, self.user)
                    with self.assertRaises(PermissionDenied):
                        service.complete_return(self.user, record.pk)
                record.refresh_from_db()
                self.assertFalse(record.is_completed)
                self.assertIsNone(record.completed_at)
