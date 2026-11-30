from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.error_response import error_response
from common.views import BaseDetailAPIView, BaseListCreateAPIView, BasePagination

from .forms import assignee_name
from .models import TaskStatus
from .permissions import ADD_STATUS, CHANGE_STATUS, DELETE_STATUS, VIEW_STATUSES, can_list_tasks, visible_tasks
from .serializers import ActiveTaskStatusSerializer, TaskStatusSerializer
from .services import (
    InvalidTaskForm, OpenSubtasks, archive_task, create_task, subtask_progress, task_groups, task_list,
    update_task,
)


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


@method_decorator(never_cache, name='dispatch')
class TaskAPIView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def tasks(self):
        return visible_tasks(self.request.user).select_related('assigned_to__account', 'parent', 'status')

    def task(self):
        return get_object_or_404(self.tasks(), pk=self.kwargs['pk'])

    def collection(self, queryset, serialize):
        paginator = BasePagination()
        page = paginator.paginate_queryset(queryset, self.request, view=self)
        return paginator.get_paginated_response([serialize(item) for item in page])

    def payload(self, *, status_only=False, confirm=False):
        data = self.request.data
        if not isinstance(data, dict):
            raise ValidationError({'detail': 'Send a JSON object.'})
        fields = {'status'} if status_only else {'title', 'description', 'assigned_to', 'status', 'group'}
        if confirm:
            fields.add('confirm_open_subtasks')
        if unknown := data.keys() - fields:
            raise ValidationError({field: 'This field cannot be changed here.' for field in sorted(unknown)})
        return data

    def handle_exception(self, exc):
        if isinstance(exc, InvalidTaskForm):
            errors = exc.form.errors
            if 'confirm_open_subtasks' in errors:
                return error_response(400, code='confirmation_required', message=errors['confirm_open_subtasks'][0])
            exc = ValidationError({key: list(messages) for key, messages in errors.items()})
        if isinstance(exc, OpenSubtasks):
            return error_response(409, code='open_subtasks', message=str(exc))
        return super().handle_exception(exc)


class TaskListAPIView(TaskAPIView):
    def get(self, request):
        if not can_list_tasks(request.user):
            raise PermissionDenied
        return self.collection(task_list(request.user, request.query_params), task_data)

    def post(self, request):
        task = create_task(request.user, self.payload())
        return Response(task_data(task), status=status.HTTP_201_CREATED)


class ResponsibilityAPIView(TaskAPIView):
    def get(self, request):
        return self.collection(task_list(request.user, request.query_params, responsibility=True), task_data)


class TaskGroupsAPIView(TaskAPIView):
    def get(self, request):
        if request.query_params.get('group', '').strip():
            return self.collection(task_list(request.user, request.query_params), task_data)
        return self.collection(task_groups(request.user), lambda group: {
            'name': group['name'], 'task_count': group['task_count'],
        })


class TaskStatusListCreateAPIView(BaseListCreateAPIView):
    queryset = TaskStatus.objects.all()
    serializer_class = TaskStatusSerializer
    required_permissions = {'GET': (VIEW_STATUSES,), 'POST': (VIEW_STATUSES, ADD_STATUS)}
    response_key = 'task_status'
    search_fields = ['name', 'code']
    ordering = TaskStatus._meta.ordering

    def is_status_picker(self):
        return (self.request.method in ('GET', 'HEAD', 'OPTIONS')
                and self.request.query_params.get('include_inactive') != '1')

    def get_permissions(self):
        return [IsAuthenticated()] if self.is_status_picker() else super().get_permissions()

    def get_queryset(self):
        queryset = super().get_queryset()
        return queryset.filter(is_active=True) if self.is_status_picker() else queryset

    def get_serializer_class(self):
        return ActiveTaskStatusSerializer if self.is_status_picker() else super().get_serializer_class()


class TaskStatusDetailAPIView(BaseDetailAPIView):
    queryset = TaskStatus.objects.all()
    serializer_class = TaskStatusSerializer
    required_permissions = {
        'GET': (VIEW_STATUSES,),
        'PUT': (VIEW_STATUSES, CHANGE_STATUS),
        'PATCH': (VIEW_STATUSES, CHANGE_STATUS),
        'DELETE': (VIEW_STATUSES, DELETE_STATUS),
    }


class TaskDetailAPIView(TaskAPIView):
    def get(self, request, pk):
        task = self.task()
        visible = self.tasks()
        parent_id = task.parent_id if task.parent_id and visible.filter(pk=task.parent_id).exists() else None
        progress = subtask_progress(visible.filter(parent=task))
        return Response({**task_data(task), 'parent': parent_id, 'subtask_progress': progress})

    def patch(self, request, pk):
        task = update_task(request.user, self.task(), self.payload(confirm=True), partial=True)
        return Response(task_data(task))

    def delete(self, request, pk):
        archive_task(request.user, self.task())
        return Response(status=status.HTTP_204_NO_CONTENT)


class SubtasksAPIView(TaskAPIView):
    def get(self, request, pk):
        return self.collection(self.tasks().filter(parent=self.task()), task_data)

    def post(self, request, pk):
        task = create_task(request.user, self.payload(), parent=self.task())
        return Response(task_data(task), status=status.HTTP_201_CREATED)


class ChangeStatusAPIView(TaskAPIView):
    def post(self, request, pk):
        task = update_task(request.user, self.task(), self.payload(status_only=True, confirm=True), status_only=True)
        return Response(task_data(task))
