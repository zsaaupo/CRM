from datetime import date

from django import forms
from django.core.exceptions import ValidationError

from ..models import ProductCustomField, ProductCustomFieldValue


VIEW_PRODUCT_CUSTOM_FIELDS = ('inventory.view_productcustomfield',)
ACCESS_ADMIN_CUSTOM_FIELDS = 'inventory.access_admin_productcustomfields'
CHOICE_KINDS = (ProductCustomField.Kind.SELECT, ProductCustomField.Kind.MULTI_SELECT, ProductCustomField.Kind.RADIO)


def visible_definitions(user, *, include_disabled=False):
    definitions = ProductCustomField.objects.all()
    if not user or not user.has_perm(ACCESS_ADMIN_CUSTOM_FIELDS):
        definitions = definitions.filter(admin_only=False)
    return definitions if include_disabled else definitions.filter(is_active=True)


def normalize_value(kind, options, value):
    """Store dates and decimal values as exact JSON strings."""
    types = ProductCustomField.Kind
    if value is None or value == '' or (kind == types.MULTI_SELECT and value == []):
        return None
    if kind in (types.TEXT, types.TEXTAREA):
        maximum = 500 if kind == types.TEXT else 2000
        if not isinstance(value, str) or len(value.strip()) > maximum:
            raise ValidationError(f'Enter text of at most {maximum} characters.')
        return value.strip() or None
    if kind == types.NUMBER:
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ValidationError('Enter a valid number.')
        number = forms.DecimalField(max_digits=14, decimal_places=2).clean(value)
        return format(number, '.2f') if number is not None else None
    if kind == types.DATE:
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return value
        except (ValueError, TypeError):
            pass
        raise ValidationError('Enter a date in YYYY-MM-DD format.')
    if kind == types.CHECKBOX:
        if not isinstance(value, bool):
            raise ValidationError('Choose Yes or No.')
        return value

    keys = {option['key'] for option in options}
    if kind == types.MULTI_SELECT:
        if not isinstance(value, list) or any(not isinstance(key, str) or key not in keys for key in value):
            raise ValidationError('Choose from the available options.')
        return list(dict.fromkeys(value))
    if not isinstance(value, str) or value not in keys:
        raise ValidationError('Choose from the available options.')
    return value


def display_value(field, value):
    if field.kind == ProductCustomField.Kind.CHECKBOX:
        return 'Yes' if value else 'No'
    if field.kind in CHOICE_KINDS:
        labels = {option['key']: option['label'] for option in field.options}
        if field.kind == ProductCustomField.Kind.MULTI_SELECT:
            return ', '.join(labels.get(key, key) for key in value)
        return labels.get(value, value)
    return value


def save_values(product, values):
    for field_id, value in values.items():
        rows = ProductCustomFieldValue.objects.filter(product=product, field_id=field_id)
        if value is None:
            rows.delete()
        else:
            rows.update_or_create(product=product, field_id=field_id, defaults={'value': value})
