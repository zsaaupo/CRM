"""SSLCommerz hosted checkout and server-side verification."""
import json
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rest_framework.exceptions import APIException


class ProviderUnavailable(APIException):
    status_code = 503
    default_detail = 'The gateway is temporarily unavailable. Check the payment status before trying again.'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


BASE_URL = {'sandbox': 'https://sandbox.sslcommerz.com', 'live': 'https://securepay.sslcommerz.com'}
QUERY_PATH = '/validator/api/merchantTransIDvalidationAPI.php'
METHOD_GROUPS = {
    'mobilebanking': 'Mobile banking', 'internetbanking': 'Internet banking',
    'visa': 'Cards', 'master': 'Cards', 'amex': 'Cards', 'othercards': 'Cards',
}


def request_data(mode, path, values, *, post=False):
    url = BASE_URL[mode] + path
    encoded = urlencode(values)
    request = Request(url, data=encoded.encode()) if post else Request(f'{url}?{encoded}')
    request.add_header('Accept', 'application/json')
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            result = json.loads(response.read(256 * 1024))
    except (URLError, OSError, ValueError):
        raise ProviderUnavailable() from None
    if not isinstance(result, dict):
        raise ProviderUnavailable()
    return result


def authentication(credentials):
    return {'store_id': credentials['appkey'], 'store_passwd': credentials['appsecret']}


def hosted_url(value, mode):
    if not isinstance(value, str) or not value or len(value) > 1000:
        return ''
    if any(character.isspace() or ord(character) < 32 or character == '\\' for character in value):
        return ''
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ''
    return value if parsed.scheme == 'https' and parsed.netloc == urlsplit(BASE_URL[mode]).netloc else ''


def checkout_methods(channels, mode):
    if not isinstance(channels, list):
        return []
    methods = {}
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        code, name = channel.get('gw'), channel.get('name')
        url = hosted_url(channel.get('redirectGatewayURL'), mode)
        if not url or not isinstance(code, str) or not isinstance(name, str) or not name.strip():
            continue
        category = channel.get('type')
        group = METHOD_GROUPS.get(category, 'Other methods') if isinstance(category, str) else 'Other methods'
        methods.setdefault(code, {'name': name.strip()[:100], 'group': group, 'url': url})
    return list(methods.values())


def create_session(attempt, credentials, customer, callback, ipn, item_count):
    values = {
        **authentication(credentials), **customer, 'total_amount': attempt.amount,
        'currency': attempt.currency, 'tran_id': attempt.merchant_reference, 'success_url': callback,
        'fail_url': callback, 'cancel_url': callback, 'shipping_method': 'NO',
        'num_of_item': item_count, 'product_name': 'POS purchase', 'product_category': 'Retail',
        'product_profile': 'physical-goods',
    }
    if ipn:
        values['ipn_url'] = ipn
    response = request_data(attempt.mode, '/gwprocess/v4/api.php', values, post=True)
    if response.get('status') == 'FAILED':
        return '', []
    url = hosted_url(response.get('GatewayPageURL'), attempt.mode)
    if response.get('status') != 'SUCCESS' or not url:
        raise ProviderUnavailable()
    return url, checkout_methods(response.get('desc'), attempt.mode)


def verify(attempt, credentials, validation_id=''):
    values = {**authentication(credentials), 'format': 'json', 'v': '1'}
    if validation_id:
        result = request_data(attempt.mode, '/validator/api/validationserverAPI.php',
                              {**values, 'val_id': validation_id})
        if result.get('tran_id') != attempt.merchant_reference or result.get('status') not in ('VALID', 'VALIDATED'):
            return {}
        return result
    result = request_data(attempt.mode, QUERY_PATH, {**values, 'tran_id': attempt.merchant_reference})
    if result.get('APIConnect') != 'DONE':
        raise ProviderUnavailable()
    elements = result.get('element', [])
    if not isinstance(elements, list):
        return {}
    matches = [item for item in elements if isinstance(item, dict) and item.get('tran_id') == attempt.merchant_reference]
    return next((item for item in matches if item.get('status') in ('VALID', 'VALIDATED')),
                matches[0] if matches else {})


def query_refund(attempt, credentials, refund_reference):
    return request_data(attempt.mode, QUERY_PATH, {
        **authentication(credentials), 'format': 'json', 'v': '1', 'refund_ref_id': refund_reference,
    })
