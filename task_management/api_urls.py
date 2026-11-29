from django.urls import path

from .api_views import (
    ChangeStatusAPIView, ResponsibilityAPIView, SubtasksAPIView, TaskDetailAPIView, TaskGroupsAPIView,
    TaskListAPIView, TaskStatusDetailAPIView, TaskStatusListCreateAPIView,
)


app_name = 'task_management_api'

urlpatterns = [
    path('', TaskListAPIView.as_view(), name='list'),
    path('responsibility/', ResponsibilityAPIView.as_view(), name='responsibility'),
    path('groups/', TaskGroupsAPIView.as_view(), name='groups'),
    path('statuses/', TaskStatusListCreateAPIView.as_view(), name='statuses'),
    path('statuses/<int:pk>/', TaskStatusDetailAPIView.as_view(), name='status-detail'),
    path('<int:pk>/', TaskDetailAPIView.as_view(), name='detail'),
    path('<int:pk>/subtasks/', SubtasksAPIView.as_view(), name='subtasks'),
    path('<int:pk>/status/', ChangeStatusAPIView.as_view(), name='change-status'),
]
