from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import OuterRef, Q, Subquery
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from account.page_views import ProtectedAccountPageView
from common.views import BasePagination

from .forms import StatusSettingsForm, TaskForm, TaskStatusForm, assignee_name
from .models import Task, TaskStatus
from .permissions import (
    ADD_STATUS, ADD_TASK, ARCHIVE_TASK, CHANGE_STATUS, CHANGE_TASK, DELETE_STATUS, VIEW_STATUSES, can_add_subtask,
    can_change_status, can_list_tasks, can_manage_task, visible_tasks,
)
from .services import (
    InvalidTaskForm, OpenSubtasks, archive_task, create_task, subtask_progress, task_groups, task_list,
    update_status_settings, update_task,
)


class TaskPage(ProtectedAccountPageView):
    extra_context = {'page_section': 'tasks'}

    def get_context_data(self, **kwargs):
        route = self.request.resolver_match.url_name
        task_key = 'status-list' if route in ('add-status', 'edit-status', 'status-detail') else route
        return super().get_context_data(task_key=task_key, **kwargs)

    def page(self, queryset):
        return Paginator(queryset, BasePagination.page_size).get_page(self.request.GET.get('page'))

    def task(self):
        queryset = visible_tasks(self.request.user).select_related('parent', 'status', 'assigned_to__account')
        return get_object_or_404(queryset, pk=self.kwargs['pk'])

    def render_page(self, heading, **context):
        return self.render_to_response(self.get_context_data(page_label=heading, **context))


class TaskListPage(TaskPage):
    template_name = 'task_management/board.html'
    responsibility = False

    def has_permission(self):
        return self.responsibility or can_list_tasks(self.request.user)

    def get(self, request, **kwargs):
        heading = 'Responsibility list' if self.responsibility else 'Tasks'
        tasks = task_list(request.user, request.GET, responsibility=self.responsibility)
        user = request.user
        child_positions = Task.objects.filter(
            parent_id=OuterRef('pk'), archived_at__isnull=True,
        ).order_by('status__position').values('status__position')[:1]
        page = self.page(tasks.select_related('parent__status').annotate(last_allowed_position=Subquery(child_positions)))
        columns = self.board_columns(user, page)
        return self.render_page(
            heading, page=page, columns=columns, can_add=user.has_perm(ADD_TASK),
            board_heading=heading if self.responsibility else 'Task board',
        )

    def board_columns(self, user, tasks):
        tasks = list(tasks)
        current_status_ids = {task.status_id for task in tasks}
        statuses = list(TaskStatus.objects.filter(Q(is_active=True) | Q(pk__in=current_status_ids)))
        columns = {status.pk: {'status': status, 'cards': []} for status in statuses}
        visible_parent_ids = set(visible_tasks(user).filter(
            pk__in={task.parent_id for task in tasks if task.parent_id},
        ).values_list('pk', flat=True))
        for task in tasks:
            first_position = task.parent.status.position if task.parent_id else 1
            last_position = task.last_allowed_position
            username = task.assigned_to.get_username()
            assignee = assignee_name(task.assigned_to).strip() or username
            options = [
                {
                    'status': status,
                    'selected': status.pk == task.status_id,
                    'disabled': status.pk != task.status_id and (
                        status.position < first_position
                        or (last_position is not None and status.position > last_position)
                    ),
                }
                for status in statuses if status.is_active or status.pk == task.status_id
            ]
            columns[task.status_id]['cards'].append({
                'task': task,
                'show_parent': task.parent_id in visible_parent_ids,
                'assignee': assignee,
                'assignee_username': username,
                'assignee_initials': ''.join(word[0] for word in assignee.split()[:2]).upper(),
                'options': options,
                'limited': any(option['disabled'] for option in options),
                'can_change_status': can_change_status(user, task),
                'can_edit': can_manage_task(user, task, CHANGE_TASK),
                'can_archive': can_manage_task(user, task, ARCHIVE_TASK),
            })
        return list(columns.values())


class TaskGroupsPage(TaskPage):
    template_name = 'task_management/groups.html'

    def get(self, request, **kwargs):
        if group := request.GET.get('group', '').strip():
            self.template_name = 'task_management/list.html'
            return self.render_page(group, page=self.page(task_list(request.user, request.GET)), group=group)
        return self.render_page('Task groups', page=self.page(task_groups(request.user)))


class TaskDetailPage(TaskPage):
    template_name = 'task_management/detail.html'

    def get(self, request, **kwargs):
        user = request.user
        task = self.task()
        visible = visible_tasks(user)
        subtasks = visible.filter(parent=task)
        progress = subtask_progress(subtasks)
        return self.render_page(
            task.title, task=task, assignee=assignee_name(task.assigned_to), progress=progress,
            page=self.page(subtasks.select_related('status', 'assigned_to__account')),
            show_parent=task.parent_id is not None and visible.filter(pk=task.parent_id).exists(),
            can_add_subtask=can_add_subtask(user, task),
            can_edit=can_manage_task(user, task, CHANGE_TASK),
            can_archive=can_manage_task(user, task, ARCHIVE_TASK),
            can_change_status=can_change_status(user, task),
        )


class TaskFormPage(TaskPage):
    template_name = 'task_management/form.html'
    mode = 'add'

    def get_permission_required(self):
        return (ADD_TASK,) if self.mode == 'add' else ()

    def get_target(self):
        if self.mode == 'add':
            return None
        task = self.task()
        user = self.request.user
        allowed = {
            'subtask': can_add_subtask,
            'edit': lambda user, task: can_manage_task(user, task, CHANGE_TASK),
            'status': can_change_status,
        }[self.mode]
        if not allowed(user, task):
            raise PermissionDenied
        return task

    def show_form(self, form, task):
        headings = {'add': 'Add task', 'subtask': 'Add subtask', 'edit': 'Edit task', 'status': 'Update status'}
        can_complete = self.mode in ('edit', 'status') and not task.status.is_complete
        has_open_subtasks = can_complete and task.subtasks.filter(
            archived_at__isnull=True, status__is_complete=False,
        ).exists()
        return self.render_page(headings[self.mode], form=form, task=task, has_open_subtasks=has_open_subtasks)

    def get(self, request, **kwargs):
        task = self.get_target()
        if self.mode == 'status':
            form = TaskStatusForm(task=task)
        elif self.mode == 'edit':
            form = TaskForm(task=task)
        else:
            form = TaskForm(parent=task, initial={'assigned_to': request.user.pk})
        return self.show_form(form, task)

    def post(self, request, **kwargs):
        task = self.get_target()
        try:
            if self.mode in ('add', 'subtask'):
                result = create_task(request.user, request.POST, parent=task)
            else:
                result = update_task(request.user, task, request.POST, status_only=self.mode == 'status')
        except InvalidTaskForm as error:
            return self.show_form(error.form, task)

        messages.success(request, 'Task saved.')
        if visible_tasks(request.user).filter(pk=result.pk).exists():
            return redirect('task_management:detail', result.pk)
        if task and self.mode == 'subtask':
            return redirect('task_management:detail', task.pk)
        return redirect('task_management:responsibility')


class ArchiveTaskPage(TaskPage):
    http_method_names = ['post']

    def post(self, request, **kwargs):
        task = self.task()
        try:
            archive_task(request.user, task)
        except OpenSubtasks as error:
            messages.error(request, str(error))
            return redirect('task_management:detail', task.pk)
        messages.success(request, 'Task archived.')
        if task.parent_id and visible_tasks(request.user).filter(pk=task.parent_id).exists():
            return redirect('task_management:detail', task.parent_id)
        destination = 'list' if can_list_tasks(request.user) else 'responsibility'
        return redirect(f'task_management:{destination}')


class StatusListPage(TaskPage):
    template_name = 'inventory/list.html'
    permission_required = (VIEW_STATUSES,)

    def get(self, request, **kwargs):
        user = request.user
        can_delete = user.has_perm(DELETE_STATUS)
        return self.render_page(
            'Task statuses',
            section_label='Tasks',
            resource={'singular': 'task status', 'plural': 'task statuses'},
            list_heading='Task statuses',
            list_description='Search by status name or code.',
            hide_list_hint=True,
            can_add=user.has_perm(ADD_STATUS),
            add_label='Add status',
            add_url=reverse('task_management:add-status'),
            list_api_url=f'{reverse("task_management_api:statuses")}?include_inactive=1',
            view_url_template=reverse('task_management:status-detail', args=[0]),
            edit_url_template=reverse('task_management:edit-status', args=[0]) if user.has_perm(CHANGE_STATUS) else '',
            can_delete=can_delete,
            delete_url_template=reverse('task_management_api:status-detail', args=[0]) if can_delete else '',
            columns=[
                {'key': 'name', 'label': 'Name'},
                {'key': 'code', 'label': 'Code'},
                {'key': 'position', 'label': 'Position'},
                {'key': 'is_complete', 'label': 'Marks task complete', 'type': 'boolean'},
                {'key': 'is_active', 'label': 'Available', 'type': 'status'},
                {'key': 'actions', 'label': 'Actions'},
            ],
        )


class StatusDetailPage(TaskPage):
    template_name = 'task_management/status_detail.html'

    def get_permission_required(self):
        return (VIEW_STATUSES, DELETE_STATUS) if self.request.method == 'POST' else (VIEW_STATUSES,)

    def get(self, request, pk):
        task_status = get_object_or_404(TaskStatus, pk=pk)
        return self.render_page(task_status.name, task_status=task_status)

    def post(self, request, pk):
        task_status = get_object_or_404(TaskStatus, pk=pk)
        try:
            task_status.delete()
        except ProtectedError:
            messages.error(request, 'This status is in use. Set it to inactive to remove it from new selections.')
            return redirect('task_management:status-detail', pk)
        messages.success(request, 'Task status deleted.')
        return redirect('task_management:status-list')


class StatusFormPage(TaskPage):
    template_name = 'task_management/form.html'
    edit = False

    def get_permission_required(self):
        return (VIEW_STATUSES, CHANGE_STATUS if self.edit else ADD_STATUS)

    def status(self):
        return get_object_or_404(TaskStatus, pk=self.kwargs['pk']) if self.edit else None

    def show_form(self, form):
        return self.render_page('Edit task status' if self.edit else 'Add task status', form=form, status_settings=True)

    def get(self, request, **kwargs):
        return self.show_form(StatusSettingsForm(instance=self.status()))

    def post(self, request, **kwargs):
        form = StatusSettingsForm(request.POST, instance=self.status())
        if form.is_valid():
            actor = request.user.get_username()
            try:
                if self.edit:
                    changes = {field: form.cleaned_data[field] for field in ('name', 'description', 'position', 'is_active')}
                    update_status_settings(form.instance, {**changes, 'modified_by': actor})
                else:
                    task_status = form.save(commit=False)
                    task_status.create_by = task_status.modified_by = actor
                    task_status.save()
            except ValidationError as exc:
                form.add_error(None, exc)
            except IntegrityError:
                form.add_error(None, 'Could not save the status. Check that the name, code, and position are unique.')
            else:
                messages.success(request, 'Task status saved.')
                return redirect('task_management:status-list')
        return self.show_form(form)
