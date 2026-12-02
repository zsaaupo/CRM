import re
from uuid import uuid4

from django import forms

from .services.sms_dispatch import MAX_RECIPIENTS
from .services.sms_gateways import normalize_phone_number


class SmsTemplateForm(forms.Form):
    name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-input'}))
    content = forms.CharField(
        max_length=1000, label='Message',
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 5}),
    )
    default_sales = forms.BooleanField(label='Default for sales', required=False)
    default_ecommerce = forms.BooleanField(label='Default for e-commerce', required=False)


class CreateSmsForm(forms.Form):
    request_id = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    recipients = forms.CharField(
        max_length=2000, label='Mobile numbers',
        help_text=f'Enter one number per line, or separate numbers with commas. Up to {MAX_RECIPIENTS} unique numbers.',
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 4, 'spellcheck': 'false'}),
    )
    message = forms.CharField(
        max_length=1000,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 5}),
    )

    def clean_recipients(self):
        entries = [part.strip() for part in re.split(r'[,;\r\n]+', self.cleaned_data['recipients']) if part.strip()]
        numbers = {}
        for index, part in enumerate(entries, 1):
            try:
                numbers[normalize_phone_number(part)] = None
            except ValueError as exc:
                raise forms.ValidationError(f'Number {index}. {exc}') from exc
        if not numbers:
            raise forms.ValidationError('Enter at least one mobile number.')
        if len(numbers) > MAX_RECIPIENTS:
            raise forms.ValidationError(f'Enter at most {MAX_RECIPIENTS} unique mobile numbers.')
        return list(numbers)
