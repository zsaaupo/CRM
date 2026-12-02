from django.db.models import Q

from .models import Task


VIEW_TASKS = 'task_management.view_task'
ADD_TASK = 'task_management.add_task'
CHANGE_TASK = 'task_management.change_task'
ARCHIVE_TASK = 'task_management.delete_task'
MANAGE_ALL_SUBTASKS = 'task_management.manage_all_subtasks'
VIEW_STATUSES = 'task_management.view_taskstatus'
ADD_STATUS = 'task_management.add_taskstatus'
CHANGE_STATUS = 'task_management.change_taskstatus'
DELETE_STATUS = 'task_management.delete_taskstatus'


def can_list_tasks(user):
    return user.has_perm(VIEW_TASKS) or user.has_perm(MANAGE_ALL_SUBTASKS)


def visible_tasks(user, queryset=None):
    if queryset is None:
        queryset = Task.objects.filter(archived_at__isnull=True)
    if can_list_tasks(user):
        return queryset
    return queryset.filter(Q(assigned_to=user) | Q(parent__assigned_to=user))


def can_add_subtask(user, task):
    return task.assigned_to_id == user.pk or user.has_perm(MANAGE_ALL_SUBTASKS)


def can_manage_task(user, task, permission):
    if user.has_perm(VIEW_TASKS) and user.has_perm(permission):
        return True
    return task.parent_id is not None and (
        task.parent.assigned_to_id == user.pk or user.has_perm(MANAGE_ALL_SUBTASKS)
    )


def can_change_status(user, task):
    return task.assigned_to_id == user.pk or can_manage_task(user, task, CHANGE_TASK)
