import re
from html import unescape

from django.db import models
from django.utils.html import linebreaks, strip_tags
from nh3 import Cleaner


DESCRIPTION_CLEANER = Cleaner(
    tags={'p', 'br', 'strong', 'b', 'em', 'i', 'ul', 'ol', 'li', 'h2', 'h3', 'h4', 'blockquote', 'a'},
    attributes={'a': {'href', 'title'}, 'ol': {'start'}},
    clean_content_tags={'script', 'style', 'iframe', 'object', 'embed', 'svg', 'math', 'template'},
    url_schemes={'http', 'https', 'mailto'},
)
BLOCK_END = re.compile(r'<(?:br\s*/?|/(?:p|li|h[2-4]|blockquote))>', re.IGNORECASE)


def clean_description_html(value):
    return DESCRIPTION_CLEANER.clean(value).strip()


def plain_description(html):
    return unescape(strip_tags(BLOCK_END.sub('\n', html))).strip()


def render_description(text, html):
    if html is not None:
        return clean_description_html(html)
    return linebreaks(text, autoescape=True) if text else ''


class HTMLField(models.TextField):
    """Store sanitized HTML fragments using the database's text column."""

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return clean_description_html(value) if value is not None else None
