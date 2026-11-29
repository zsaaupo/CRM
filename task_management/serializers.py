from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from common.serializers import AUDIT_FIELDS, CatalogSerializer

from .models import TaskStatus, available_status_code, next_status_position
from .services import update_status_settings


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
