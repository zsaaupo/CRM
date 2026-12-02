from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import SimpleTestCase

from common.serializers import ReturnCompleteSerializer, model_validation_errors


class ModelValidationErrorsTests(SimpleTestCase):
    def test_preserves_field_errors_and_renames_non_field_errors(self):
        exc = DjangoValidationError({'name': ['Enter a name.'], '__all__': ['Check the record.']})
        self.assertEqual(model_validation_errors(exc), {
            'name': ['Enter a name.'],
            'non_field_errors': ['Check the record.'],
        })

    def test_maps_an_error_list_to_non_field_errors(self):
        exc = DjangoValidationError(['First error.', 'Second error.'])
        self.assertEqual(model_validation_errors(exc), {'non_field_errors': ['First error.', 'Second error.']})


class ReturnCompleteSerializerTests(SimpleTestCase):
    def test_accepts_return_ids_at_both_limits(self):
        for return_id in (1, 2**63 - 1):
            with self.subTest(return_id=return_id):
                data = {'return_id': return_id, 'is_completed': True}
                serializer = ReturnCompleteSerializer(data=data)
                self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(serializer.validated_data, data)

    def test_rejects_out_of_range_return_ids(self):
        for return_id, error_code in ((0, 'min_value'), (2**63, 'max_value')):
            with self.subTest(return_id=return_id):
                serializer = ReturnCompleteSerializer(data={'return_id': return_id, 'is_completed': True})
                self.assertFalse(serializer.is_valid())
                self.assertEqual(serializer.errors['return_id'][0].code, error_code)

    def test_requires_both_fields(self):
        serializer = ReturnCompleteSerializer(data={})
        self.assertFalse(serializer.is_valid())
        self.assertEqual({name: errors[0].code for name, errors in serializer.errors.items()}, {
            'return_id': 'required',
            'is_completed': 'required',
        })

    def test_rejects_false_completion(self):
        serializer = ReturnCompleteSerializer(data={'return_id': 1, 'is_completed': False})
        self.assertFalse(serializer.is_valid())
        self.assertEqual(serializer.errors, {
            'is_completed': ['This field must be true to complete the return.'],
        })
