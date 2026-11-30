from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, F, Min, Q, Value
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404
from django.utils import timezone

from audit_log.services.services import record_activity

from .forms import TaskForm, TaskStatusForm
from .models import Task, TaskStatus
from .permissions import (
    ADD_TASK, ARCHIVE_TASK, CHANGE_TASK, can_add_subtask, can_change_status, can_manage_task, visible_tasks,
)


class InvalidTaskForm(Exception):
    def __init__(self, form):
        self.form = form


class OpenSubtasks(Exception):
    pass


def task_list(user, params, *, responsibility=False):
    tasks = visible_tasks(user).select_related('status', 'assigned_to__account', 'parent')
    if responsibility:
        tasks = tasks.filter(assigned_to=user)
    if search := params.get('q', '').strip():
        tasks = tasks.filter(title__icontains=search)
    if group := params.get('group', '').strip():
        tasks = tasks.alias(group_key=Lower('group')).filter(group_key=Lower(Value(group)))
    return tasks


def task_groups(user):
    return visible_tasks(user).exclude(group='').order_by().values(
        group_key=Lower('group'),
    ).annotate(name=Min('group'), task_count=Count('pk')).order_by('group_key')


def subtask_progress(tasks):
    return tasks.aggregate(total=Count('pk'), completed=Count('pk', filter=Q(status__is_complete=True)))


def lock_status_order():
    # Serialize task moves and workflow edits before reading positions, including on SQLite.
    TaskStatus.objects.all().update(updated_at=F('updated_at'))


@transaction.atomic
def update_status_settings(status, changes):
    lock_status_order()
    status = get_object_or_404(TaskStatus, pk=status.pk)
    position = changes.get('position', status.position)
    if position != status.position:
        relationships = Task.objects.filter(archived_at__isnull=True, parent__archived_at__isnull=True)
        invalid = (
            Q(status=status, parent__status__position__gt=position) & ~Q(parent__status=status)
        ) | (
            Q(parent__status=status, status__position__lt=position) & ~Q(status=status)
        )
        if relationships.filter(invalid).exists():
            raise ValidationError({'position': 'This position would put a subtask behind its parent.'})
    for field, value in changes.items():
        setattr(status, field, value)
    status.save(update_fields=[*changes, 'updated_at'])
    return status


def validate_task_position(form, user, parent, subtasks=None):
    position = form.cleaned_data['status'].position
    if parent is not None and position < parent.status.position:
        form.add_error('status', f'Select a status at position {parent.status.position} or later to match the parent task.')
        raise InvalidTaskForm(form)
    if subtasks is not None:
        blockers = subtasks.filter(status__position__lt=position)
        if blockers.exists():
            names = list(visible_tasks(user, blockers).values_list('title', flat=True)[:3])
            message = 'Move the subtasks to this status position or later before moving the parent task.'
            if names:
                message += ' Blocking subtasks you can view: ' + ', '.join(names) + '.'
            form.add_error('status', message)
            raise InvalidTaskForm(form)


def lock_task(pk):
    # Acquire the write lock before reading the task or its children, including on SQLite.
    Task.objects.filter(pk=pk).update(updated_at=F('updated_at'))


def locked_visible_task(user, snapshot):
    # Changes to a child lock the parent first so status and archive checks are serialized.
    if snapshot.parent_id is not None:
        lock_task(snapshot.parent_id)
    lock_task(snapshot.pk)
    return get_object_or_404(visible_tasks(user).select_related('status', 'parent__status'), pk=snapshot.pk)


@transaction.atomic
def create_task(user, data, *, parent=None):
    lock_status_order()
    if parent is not None:
        lock_task(parent.pk)
        parent = get_object_or_404(visible_tasks(user).select_related('status'), pk=parent.pk)
        if not can_add_subtask(user, parent):
            raise PermissionDenied
    elif not user.has_perm(ADD_TASK):
        raise PermissionDenied

    form = TaskForm(data, parent=parent)
    if not form.is_valid():
        raise InvalidTaskForm(form)
    validate_task_position(form, user, parent)
    username = user.get_username()
    task = Task.objects.create(parent=parent, created_by=user, create_by=username, modified_by=username,
                               **form.cleaned_data)
    record_activity(task, 'created', actor=user)
    return task


@transaction.atomic
def update_task(user, snapshot, data, *, status_only=False, partial=False):
    lock_status_order()
    task = locked_visible_task(user, snapshot)
    if status_only:
        allowed = can_change_status(user, task)
        form_class = TaskStatusForm
    else:
        allowed = can_manage_task(user, task, CHANGE_TASK)
        form_class = TaskForm
    if not allowed:
        raise PermissionDenied

    if partial:
        initial = form_class(task=task).initial
        data = {**initial, **data}
    form = form_class(data, task=task)
    if not form.is_valid():
        raise InvalidTaskForm(form)

    changes = form.cleaned_data
    confirmed = changes.pop('confirm_open_subtasks')
    status = changes['status']
    if status.pk != task.status_id:
        subtasks = task.subtasks.filter(archived_at__isnull=True)
        validate_task_position(form, user, task.parent, subtasks)
        if status.is_complete and not task.status.is_complete and not confirmed:
            if subtasks.filter(status__is_complete=False).exists():
                form.add_error('confirm_open_subtasks', 'This task has open subtasks. Confirm to mark it complete.')
                raise InvalidTaskForm(form)

    changed_fields = [field for field, value in changes.items() if getattr(task, field) != value]
    if changed_fields:
        for field in changed_fields:
            setattr(task, field, changes[field])
        task.modified_by = user.get_username()
        task.save(update_fields=[*changed_fields, 'modified_by', 'updated_at'])
        if 'assigned_to' in changed_fields:
            record_activity(task, 'reassigned', actor=user)
        if 'status' in changed_fields:
            record_activity(task, 'status_changed', actor=user)
        if set(changed_fields) - {'assigned_to', 'status'}:
            record_activity(task, 'updated', actor=user)
    return task


@transaction.atomic
def archive_task(user, snapshot):
    task = locked_visible_task(user, snapshot)
    if not can_manage_task(user, task, ARCHIVE_TASK):
        raise PermissionDenied
    if task.subtasks.filter(archived_at__isnull=True).exists():
        raise OpenSubtasks('Archive the subtasks before archiving this task.')
    task.archived_at = timezone.now()
    task.modified_by = user.get_username()
    task.save(update_fields=['archived_at', 'modified_by', 'updated_at'])
    record_activity(task, 'archived', actor=user)
