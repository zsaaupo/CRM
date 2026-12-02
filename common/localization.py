from django.conf import settings
from django.db import OperationalError, ProgrammingError
from django.utils import translation
from django.utils.cache import patch_vary_headers

from .models import LanguageSettings


LANGUAGE_VIEW = ('common.view_languagesettings',)
LANGUAGE_CHANGE = (*LANGUAGE_VIEW, 'common.change_languagesettings')
LANGUAGE_SESSION_KEY = 'workspace_language'


def language_options():
    installed = dict(settings.LANGUAGES)
    fallback = settings.LANGUAGE_CODE if settings.LANGUAGE_CODE in installed else next(iter(installed), settings.LANGUAGE_CODE)
    fallback_languages = {fallback: installed.get(fallback, fallback)}
    try:
        config = LanguageSettings.objects.filter(pk=1).first()
    except (OperationalError, ProgrammingError):
        config = None
    if config is None:
        return fallback_languages, fallback
    enabled = {code: name for code, name in installed.items() if code in config.enabled_languages}
    if not enabled:
        return fallback_languages, fallback
    default = config.default_language if config.default_language in enabled else next(iter(enabled))
    return enabled, default


def workspace_locale(get_response):
    def middleware(request):
        enabled, default = language_options()
        preference = request.session.get(LANGUAGE_SESSION_KEY) if request.user.is_authenticated else None
        code = preference if preference in enabled else default
        request.workspace_languages = enabled
        request.LANGUAGE_CODE = code
        with translation.override(code):
            response = get_response(request)
        response.headers.setdefault('Content-Language', code)
        patch_vary_headers(response, ('Cookie',))
        return response
    return middleware
