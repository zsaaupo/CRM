from django.middleware.clickjacking import XFrameOptionsMiddleware
from django.utils.cache import patch_vary_headers


class WorkspaceFrameOptionsMiddleware(XFrameOptionsMiddleware):
    def get_xframe_options_value(self, request, response):
        if response.headers.get('Content-Type', '').split(';', 1)[0] == 'text/html':
            patch_vary_headers(response, ('Sec-Fetch-Dest', 'Sec-Fetch-Site'))
            if request.headers.get('Sec-Fetch-Dest') == 'iframe' and request.headers.get('Sec-Fetch-Site') == 'same-origin':
                return 'SAMEORIGIN'
        return super().get_xframe_options_value(request, response)
