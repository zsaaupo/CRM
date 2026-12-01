from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from common.serializers import AUDIT_FIELDS, CatalogSerializer

from .forms import assignee_name
from .models import TaskStatus, available_status_code, next_status_position
from .services import update_status_settings


def task_data(task):
    return {
        'id': task.pk,
        'title': task.title,
        'description': task.description,
        'assigned_to': task.assigned_to_id,
        'assigned_to_name': assignee_name(task.assigned_to),
        'status': task.status_id,
        'status_name': task.status.name,
        'status_position': task.status.position,
        'is_complete': task.status.is_complete,
        'is_subtask': task.parent_id is not None,
        'group': task.group,
    }


class ActiveTaskStatusSerializer(serializers.ModelSerializer):
    class Meta:
        model = TaskStatus
        fields = ['id', 'name', 'position', 'is_complete']


class TaskStatusSerializer(CatalogSerializer):
    def validate_code(self, value):
        if self.instance and value != self.instance.code:
            raise serializers.ValidationError('The code cannot be changed after creation.')
        return value

    def validate_is_complete(self, value):
        if self.instance and value != self.instance.is_complete:
            raise serializers.ValidationError('The completion flag cannot be changed after creation.')
        return value

    def validate(self, attrs):
        if self.instance is None:
            if not attrs.get('code'):
                attrs['code'] = available_status_code(attrs['name'])
            if 'position' not in attrs:
                attrs['position'] = next_status_position()
        return super().validate(attrs)

    def update(self, instance, validated_data):
        try:
            return update_status_settings(instance, validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc

    class Meta:
        model = TaskStatus
        fields = ['id', 'name', 'code', 'position', 'description', 'is_active', 'is_complete', *AUDIT_FIELDS[1:]]
        read_only_fields = AUDIT_FIELDS
        extra_kwargs = {'code': {'required': False, 'allow_blank': True}, 'position': {'required': False}}
