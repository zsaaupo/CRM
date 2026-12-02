from decimal import Decimal

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from common.services.returns import sum_returned_quantities, validate_stored_return_quantities


class ReturnQuantityTests(SimpleTestCase):
    def test_totals_sum_fractional_quantities_per_line_and_default_to_decimal_zero(self):
        returned = sum_returned_quantities([
            (1, Decimal('0.123456')),
            (2, Decimal('0.400001')),
            (1, Decimal('0.400001')),
        ])
        self.assertEqual(returned, {1: Decimal('0.523457'), 2: Decimal('0.400001')})
        self.assertIs(returned.default_factory, Decimal)
        self.assertEqual(returned[3], Decimal('0'))

    def test_stored_quantities_accept_an_exact_match(self):
        quantities = {1: Decimal('1.000001'), 2: Decimal('2.000002')}
        validate_stored_return_quantities(reversed(quantities.items()), quantities)

    def test_stored_quantities_reject_distinct_values_and_source_lines(self):
        expected = {1: Decimal('1.000001')}
        for rows in ([], [(1, Decimal('1.000002'))], [(1, expected[1]), (2, Decimal('1'))]):
            with self.subTest(rows=rows):
                with self.assertRaises(ValidationError) as caught:
                    validate_stored_return_quantities(rows, expected)
                self.assertEqual(caught.exception.detail, {
                    'items': 'The database could not store the entered return quantities exactly.',
                })
