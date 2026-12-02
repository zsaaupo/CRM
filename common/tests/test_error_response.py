from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.test import APIClient

from common.error_response import drf_exception_handler


class UniversalAPIErrorTests(TestCase):
    def test_nested_field_errors_keep_line_numbers_and_messages(self):
        error = ValidationError({'items': [{}, {'quantity': ['Enter a quantity above zero.']}],
                                 'end_date': ['Choose a later date.']})
        response = drf_exception_handler(error, {})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {
            'code': 'validation_error', 'message': 'Check the highlighted fields.',
            'errors': {'items.1.quantity': ['Enter a quantity above zero.'], 'end_date': ['Choose a later date.']},
        })
        throttled = drf_exception_handler(Throttled(wait=7), {})
        self.assertEqual(throttled.status_code, 429)
        self.assertEqual(throttled['Retry-After'], '7')
        self.assertEqual(throttled.data['code'], 'throttled')

    def test_drf_and_django_rejections_use_the_same_contract(self):
        client = APIClient(enforce_csrf_checks=True)
        login = reverse('account:login')
        csrf_failure = client.post(login, {}, format='json')
        self.assertEqual(csrf_failure.status_code, 403)
        self.assertEqual(csrf_failure.json()['code'], 'csrf_failed')
        token = client.get(login).json()['csrfToken']
        malformed = client.post(login, '{"email":', content_type='application/json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()['code'], 'invalid_json')
        denied = client.get(reverse('task_management_api:list'))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()['code'], 'not_authenticated')
        self.assertRedirects(client.get(reverse('task_management:list')), reverse('account_pages:login'))

        client.force_login(get_user_model().objects.create_superuser('api-error-admin'))
        report = reverse('report:analytics-daily-sale')
        invalid = client.get(report, {'start_date': 'invalid'})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()['errors']['start_date'], ['Enter a valid date.'])
        method = client.post(report, {}, format='json', HTTP_X_CSRFTOKEN=client.get(login).json()['csrfToken'])
        self.assertEqual(method.status_code, 405)
        self.assertEqual(method.json()['code'], 'method_not_allowed')
        self.assertIn('GET', method['Allow'])

    @override_settings(DEBUG=True)
    def test_api_fallback_handles_missing_routes_and_hides_server_errors(self):
        missing = self.client.get('/tasks/api/does-not-exist/')
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()['code'], 'not_found')
        page = self.client.get('/tasks/not-a-page/')
        self.assertIn('text/html', page['Content-Type'])

        self.client.raise_request_exception = False
        self.client.force_login(get_user_model().objects.create_superuser('api-error-admin'))
        with (
            patch('task_management.api_views.create_task', side_effect=RuntimeError('private failure details')),
            self.assertLogs('common.error_response', level='ERROR') as logs,
        ):
            failed = self.client.post(reverse('task_management_api:list'), {}, content_type='application/json')
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.json(), {
            'code': 'internal_error', 'message': 'Something went wrong. Please try again.',
        })
        self.assertIn('POST /tasks/api/', logs.output[0])

    def test_unauthenticated_json_finance_reports_and_leave_conflict_codes(self):
        for route in ('accounting:balance-sheet', 'accounting:daybook'):
            response = self.client.get(reverse(route))
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()['code'], 'not_authenticated')

        from hrm.api_views import LeaveReviewConflict
        conflict = drf_exception_handler(LeaveReviewConflict(), {})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['code'], 'leave_review_conflict')
