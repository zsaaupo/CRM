from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

from django.test import SimpleTestCase

from purchase import models as purchase
from sale import models as sale


class TradeCalculationTests(SimpleTestCase):
    def test_unsaved_orders_add_shipping_without_querying_items(self):
        shipping = Decimal('1.23')
        for model in (purchase.PurchaseOrder, sale.SalesOrder):
            with self.subTest(model=model.__name__):
                order = model(shipping_cost=shipping)
                self.assertEqual(order.calculate_totals(), (Decimal('0.00'), Decimal('0.00'), shipping))

    def test_sales_totals_use_explicit_items_including_an_empty_list(self):
        shipping = Decimal('0.01')
        order = sale.SalesOrder(id=1, shipping_cost=shipping)
        self.assertEqual(order.calculate_totals(items=[]), (Decimal('0.00'), Decimal('0.00'), shipping))

        items = iter([
            sale.SalesOrderItem(quantity=2, unit_price='4.50', discount_amount='0.25', tax_rate=10),
            sale.SalesOrderItem(quantity=1, unit_price='1.25'),
        ])
        self.assertEqual(order.calculate_totals(items=items), (
            Decimal('10.00'), Decimal('0.88'), Decimal('10.89'),
        ))

    def test_pos_and_standard_lines_round_half_up_before_calculating_tax(self):
        expected = (Decimal('0.01'), Decimal('0.01'), Decimal('0.02'))
        for pos_line in (False, True):
            with self.subTest(pos_line=pos_line):
                line = sale.SalesOrderItem(quantity='0.05', unit_price='0.10', tax_rate=50, pos_line=pos_line)
                self.assertEqual(line.calculate_amounts(), expected)


class DocumentNumberTests(SimpleTestCase):
    def test_document_defaults_keep_the_original_generators_and_number_formats(self):
        identifier = UUID('00112233-4455-4677-8899-aabbccddeeff')
        cases = (
            (purchase.PurchaseOrder, 'order_number', purchase.generate_order_number, 'PO'),
            (purchase.PurchaseReturn, 'return_number', purchase.generate_return_number, 'PR'),
            (sale.SalesOrder, 'order_number', sale.generate_order_number, 'SO'),
            (sale.SalesReturn, 'return_number', sale.generate_return_number, 'SR'),
            (sale.SalesQuotation, 'quotation_number', sale.generate_quotation_number, 'SQ'),
            (sale.Chalan, 'chalan_number', sale.generate_chalan_number, 'CH'),
            (sale.PackingSlip, 'slip_number', sale.generate_packing_slip_number, 'PS'),
        )
        with patch('uuid.uuid4', return_value=identifier):
            for model, field_name, generator, prefix in cases:
                with self.subTest(model=model.__name__):
                    field = model._meta.get_field(field_name)
                    self.assertIs(field.default, generator)
                    self.assertEqual(field.get_default(), f'{prefix}-00112233445546778899AABBCCDDEEFF')
