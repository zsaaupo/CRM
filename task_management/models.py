from itertools import count

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Max
from django.db.models.functions import Lower
from django.utils.text import slugify

from common.models import Status, TimeStampedModel


class TaskStatus(Status):
    is_complete = models.BooleanField(default=False)
    position = models.PositiveIntegerField(unique=True, validators=[MinValueValidator(1)])

    class Meta(Status.Meta):
        ordering = ['position', 'pk']
        verbose_name_plural = 'task statuses'
        constraints = [
            models.UniqueConstraint(Lower('name'), name='task_status_name_ci_unique'),
            models.CheckConstraint(condition=models.Q(position__gte=1), name='task_status_position_positive'),
        ]


def next_status_position():
    return (TaskStatus.objects.aggregate(last=Max('position'))['last'] or 0) + 1


def available_status_code(name):
    max_length = TaskStatus._meta.get_field('code').max_length
    base = slugify(name)[:max_length].rstrip('-_') or 'status'
    code = base
    for number in count(2):
        if not TaskStatus.objects.filter(code=code).exists():
            return code
        suffix = f'-{number}'
        code = f'{base[:max_length - len(suffix)]}{suffix}'


class Task(TimeStampedModel):
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    assigned_to = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='assigned_tasks')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='created_tasks')
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='subtasks')
    status = models.ForeignKey(TaskStatus, on_delete=models.PROTECT, related_name='tasks')
    group = models.CharField(max_length=80, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta(TimeStampedModel.Meta):
        ordering = ['-created_at', '-pk']
        default_permissions = ('view', 'add', 'change', 'delete')
        permissions = [('manage_all_subtasks', 'Can manage subtasks under any task')]
        indexes = [
            models.Index(fields=['assigned_to', 'archived_at'], name='task_assignee_archive_idx'),
            models.Index(fields=['parent', 'archived_at'], name='task_parent_archive_idx'),
        ]

    def __str__(self):
        return self.title
