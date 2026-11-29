import json
import logging
from collections.abc import Mapping

from django.http import JsonResponse
from django.views.csrf import csrf_failure as django_csrf_failure
from rest_framework.exceptions import NotAuthenticated, ParseError, ValidationError
from rest_framework.views import exception_handler

logger = logging.getLogger(__name__)


DEFAULTS = {
    400: ('bad_request', 'Check the request and try again.'),
    401: ('not_authenticated', 'Sign in to continue.'),
    403: ('permission_denied', 'You do not have permission to perform this action.'),
    404: ('not_found', 'This record or API endpoint could not be found.'),
    405: ('method_not_allowed', 'This request method is not supported.'),
    406: ('not_acceptable', 'The requested response format is unavailable.'),
    409: ('conflict', 'The record has changed. Refresh and try again.'),
    413: ('request_too_large', 'The request is too large.'),
    415: ('unsupported_media_type', 'This request format is not supported.'),
    429: ('throttled', 'Too many requests. Wait and try again.'),
    503: ('service_unavailable', 'The service is temporarily unavailable. Please try again.'),
}


def field_errors(errors):
    fields = {}

    def collect(value, path):
        if isinstance(value, Mapping):
            if isinstance(value.get('message'), str) and set(value) == {'message', 'code'}:
                collect(value['message'], path)
                return
            for key, item in value.items():
                collect(item, f'{path}.{key}' if path else str(key))
        elif isinstance(value, (tuple, list)):
            if all(isinstance(item, str) for item in value):
                if value:
                    fields.setdefault(path or 'non_field_errors', []).extend(map(str, value))
            else:
                for index, item in enumerate(value):
                    collect(item, f'{path}.{index}' if path else str(index))
        elif value is not None:
            fields.setdefault(path or 'non_field_errors', []).append(str(value))

    collect(errors, '')
    return fields


def error_response(status, *, code=None, message=None, errors=None, data=None, response=None):
    """Build the same error body for Django views and existing DRF responses."""
    default_code, default_message = DEFAULTS.get(
        status, ('internal_error', 'Something went wrong. Please try again.') if status >= 500
        else ('request_failed', 'The request could not be completed.'),
    )
    fields = field_errors(errors) if errors else {}
    if status == 500:
        code, message, fields, data = None, None, {}, None
    if not code and status == 400 and fields:
        code = 'validation_error'
        message = message or (' '.join(fields['non_field_errors']) if set(fields) == {'non_field_errors'}
                              else 'Check the highlighted fields.')
    payload = {'code': code or default_code, 'message': str(message or default_message)}
    if fields:
        payload['errors'] = fields
    if data is not None:
        payload['data'] = data
    if response is None:
        return JsonResponse(payload, status=status)
    response.data = payload
    return response


def drf_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is None:
        return None
    body = response.data
    detail = body.get('detail') if isinstance(body, Mapping) else None
    code = getattr(detail, 'code', None)
    if isinstance(exc, ParseError):
        content_type = getattr(context.get('request'), 'content_type', '') or ''
        is_json = content_type.partition(';')[0] == 'application/json'
        return error_response(
            response.status_code, code='invalid_json' if is_json else 'invalid_request_body',
            message='Send a valid JSON request body.' if is_json else 'Send a valid request body.', response=response,
        )
    if isinstance(exc, NotAuthenticated):
        return error_response(response.status_code, code='not_authenticated',
                              message='Sign in to continue.', response=response)
    if isinstance(detail, str) and detail.startswith('CSRF Failed:'):
        return error_response(response.status_code, code='csrf_failed',
                              message='Refresh this page and try again.', response=response)
    if isinstance(exc, ValidationError) or not isinstance(detail, str):
        validation = {key: value for key, value in body.items() if key != 'detail'} if isinstance(body, Mapping) else body
        message = detail if isinstance(detail, str) else None
        if isinstance(body, Mapping) and isinstance(detail, (list, dict)):
            validation['non_field_errors'] = detail
        if isinstance(exc, ValidationError):
            return error_response(response.status_code, code=None if validation else 'validation_error',
                                  message=message, errors=validation, response=response)
        return error_response(response.status_code, errors=validation, response=response)
    return error_response(response.status_code, code=code, message=detail, response=response)


def is_api_request(request):
    parts = request.path_info.lstrip('/').split('/', 2)
    return 'api' in parts[:2]


def csrf_failure(request, reason=''):
    if is_api_request(request):
        return error_response(403, code='csrf_failed', message='Refresh this page and try again.')
    return django_csrf_failure(request, reason=reason)


class APIErrorResponseMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code < 400 or not is_api_request(request):
            return response
        replacement = self.normalize(response)
        if replacement is response:
            return response
        for name, value in response.headers.items():
            if name.lower() not in {'content-type', 'content-length', 'content-encoding', 'content-disposition'}:
                replacement.headers[name] = value
        replacement.cookies = response.cookies
        return replacement

    def normalize(self, response):
        status = response.status_code
        if status == 500:
            logger.error(
                'Internal server error: %s %s → 500',
                getattr(response, 'wsgi_request', None) and response.wsgi_request.method or '?',
                getattr(response, 'wsgi_request', None) and response.wsgi_request.path or '?',
                exc_info=False,
            )
            return error_response(status)
        is_json = response.headers.get('Content-Type', '').startswith('application/json')
        body = getattr(response, 'data', None)
        if body is None and is_json and not response.streaming:
            try:
                body = json.loads(response.content)
            except (ValueError, UnicodeError):
                pass
        if isinstance(body, Mapping):
            if isinstance(body.get('code'), str) and isinstance(body.get('message'), str):
                return response if is_json else JsonResponse(body, status=status)
            message = body.get('detail', body.get('message'))
            errors = body.get('errors', {key: value for key, value in body.items() if key not in ('message', 'detail')})
            return error_response(status, message=message if isinstance(message, str) else None, errors=errors)
        return error_response(status)
