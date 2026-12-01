from django.urls import path

from .page_views import (
    ArchiveTaskPage, StatusDetailPage, StatusFormPage, StatusListPage, TaskDetailPage, TaskFormPage,
    TaskGroupsPage, TaskListPage,
)


app_name = 'task_management'

urlpatterns = [
    path('', TaskListPage.as_view(), name='list'),
    path('responsibility/', TaskListPage.as_view(responsibility=True), name='responsibility'),
    path('groups/', TaskGroupsPage.as_view(), name='groups'),
    path('add/', TaskFormPage.as_view(), name='add'),
    path('<int:pk>/', TaskDetailPage.as_view(), name='detail'),
    path('<int:pk>/edit/', TaskFormPage.as_view(mode='edit'), name='edit'),
    path('<int:pk>/status/', TaskFormPage.as_view(mode='status'), name='change-status'),
    path('<int:pk>/subtasks/add/', TaskFormPage.as_view(mode='subtask'), name='add-subtask'),
    path('<int:pk>/archive/', ArchiveTaskPage.as_view(), name='archive'),
    path('statuses/', StatusListPage.as_view(), name='status-list'),
    path('statuses/add/', StatusFormPage.as_view(), name='add-status'),
    path('statuses/<int:pk>/', StatusDetailPage.as_view(), name='status-detail'),
    path('statuses/<int:pk>/edit/', StatusFormPage.as_view(edit=True), name='edit-status'),
]
