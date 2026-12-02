from django.db import OperationalError
from django.test import SimpleTestCase

from common.concurrency import is_lock_or_deadlock, is_operational_lock_error


class LockErrorTests(SimpleTestCase):
    def test_recognizes_lock_and_deadlock_messages_case_insensitively(self):
        for message in ('database table is LOCKED', 'DEADLOCK detected'):
            with self.subTest(message=message):
                error = OperationalError(message)
                self.assertTrue(is_lock_or_deadlock(error))
                self.assertTrue(is_operational_lock_error(error))

    def test_unrelated_operational_errors_are_not_lock_errors(self):
        error = OperationalError('Disk I/O error')
        self.assertFalse(is_lock_or_deadlock(error))
        self.assertFalse(is_operational_lock_error(error))

    def test_only_the_message_classifier_accepts_other_exception_types(self):
        error = RuntimeError('database is locked')
        self.assertTrue(is_lock_or_deadlock(error))
        self.assertFalse(is_operational_lock_error(error))
