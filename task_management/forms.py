from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q

from .models import TaskStatus, available_status_code, next_status_position


class AssigneeField(forms.ModelChoiceField):
    def label_from_instance(self, user):
        return assignee_name(user)


def assignee_name(user):
    return (getattr(getattr(user, 'account', None), 'full_name', '') or user.get_full_name()
            or user.get_username())


class TaskStatusForm(forms.Form):
    status = forms.ModelChoiceField(queryset=TaskStatus.objects.none())
    confirm_open_subtasks = forms.BooleanField(
        required=False, label='Mark complete even though subtasks are still open',
    )

    def __init__(self, *args, task=None, parent=None, **kwargs):
        super().__init__(*args, **kwargs)
        active = Q(is_active=True)
        if task:
            active |= Q(pk=task.status_id)
            self.initial['status'] = task.status_id
        else:
            default_statuses = TaskStatus.objects.filter(is_active=True)
            if parent is not None:
                default_status = default_statuses.filter(position__gte=parent.status.position).first()
            else:
                default_status = default_statuses.filter(is_complete=False).first() or default_statuses.first()
            self.initial['status'] = default_status.pk if default_status else None
            self.fields.pop('confirm_open_subtasks')
        self.fields['status'].queryset = TaskStatus.objects.filter(active)
        self.fields['status'].widget.attrs['class'] = 'form-input'


class TaskForm(TaskStatusForm):
    title = forms.CharField(max_length=200, widget=forms.TextInput(attrs={'class': 'form-input'}))
    description = forms.CharField(
        required=False, widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 4}),
    )
    assigned_to = AssigneeField(queryset=get_user_model().objects.none())
    group = forms.CharField(max_length=80, required=False, widget=forms.TextInput(attrs={'class': 'form-input'}))
    field_order = ['title', 'description', 'assigned_to', 'status', 'group', 'confirm_open_subtasks']

    def __init__(self, *args, task=None, parent=None, **kwargs):
        super().__init__(*args, task=task, parent=parent, **kwargs)
        eligible = Q(is_active=True)
        if task:
            eligible |= Q(pk=task.assigned_to_id)
            self.initial.update(title=task.title, description=task.description,
                                assigned_to=task.assigned_to_id, group=task.group)
        self.fields['assigned_to'].queryset = get_user_model().objects.filter(eligible).select_related(
            'account',
        ).order_by('username', 'pk')
        self.fields['assigned_to'].widget.attrs['class'] = 'form-input'


class StatusSettingsForm(forms.ModelForm):
    class Meta:
        model = TaskStatus
        fields = ['name', 'code', 'position', 'description', 'is_complete', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input'}),
            'code': forms.TextInput(attrs={'class': 'form-input'}),
            'position': forms.NumberInput(attrs={'class': 'form-input'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['code'].disabled = True
            self.fields['is_complete'].disabled = True
        else:
            self.fields['code'].required = False
            self.fields['code'].help_text = 'Leave blank to generate a code from the name.'
            self.initial['position'] = next_status_position()
        self.fields['position'].required = False
        self.fields['position'].help_text = 'Columns appear from lowest to highest position.'

    def clean_position(self):
        position = self.cleaned_data['position']
        return self.initial.get('position') if position is None else position

    def clean_code(self):
        code = self.cleaned_data['code']
        if not code and self.cleaned_data.get('name'):
            return available_status_code(self.cleaned_data['name'])
        return code
