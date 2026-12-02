from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from account.models import Account
from audit_log.models import AuditLog
from audit_log.services.services import visible_logs

from .models import Task, TaskStatus


class TaskManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser('administrator')
        cls.owner = users.create_user('owner')
        cls.assignee = users.create_user('assignee')
        cls.other = users.create_user('other')
        cls.coordinator = users.create_user('coordinator')
        role = Group.objects.create(name='Subtask coordinator')
        role.permissions.add(Permission.objects.get(content_type__app_label='task_management',
                                                   codename='manage_all_subtasks'))
        cls.coordinator.groups.add(role)
        cls.open = TaskStatus.objects.get(code='to-do')
        cls.progress = TaskStatus.objects.get(code='in-progress')
        cls.done = TaskStatus.objects.get(code='done')
        cls.declined = TaskStatus.objects.get(code='declined')
        cls.parent = Task.objects.create(title='Stock check', assigned_to=cls.owner, created_by=cls.admin,
                                         status=cls.open, group='Operations')

    def setUp(self):
        self.api = APIClient()

    def api_url(self, name, task=None):
        return reverse(f'task_management_api:{name}', args=[task.pk] if task else [])

    def create_child(self, actor, parent, assignee, *, title='Count stock', group='', task_status=None):
        self.api.force_login(actor)
        response = self.api.post(self.api_url('subtasks', parent), {
            'title': title, 'assigned_to': assignee.pk, 'status': (task_status or self.open).pk, 'group': group,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return Task.objects.get(pk=response.data['id'])

    def test_delegation_without_role_grants_and_responsibility_list(self):
        child = self.create_child(self.owner, self.parent, self.assignee)
        self.api.force_login(self.assignee)
        self.assertEqual(self.api.get(self.api_url('list')).status_code, 403)
        response = self.api.get(self.api_url('responsibility'))
        self.assertEqual([row['id'] for row in response.data['results']], [child.pk])
        self.assertEqual(self.api.get(self.api_url('detail', self.parent)).status_code, 404)
        self.assertIsNone(self.api.get(self.api_url('detail', child)).data['parent'])
        grandchild = self.create_child(self.assignee, child, self.assignee, title='Verify counts')

        self.api.force_login(self.owner)
        self.assertEqual(self.api.get(self.api_url('detail', grandchild)).status_code, 404)
        denied = self.api.post(self.api_url('subtasks', child), {
            'title': 'Unpermitted delegation', 'assigned_to': self.owner.pk, 'status': self.open.pk,
        }, format='json')
        self.assertEqual(denied.status_code, 403)

    def test_reassignment_transfers_permissions_and_audits_archive(self):
        child = self.create_child(self.owner, self.parent, self.assignee)
        self.api.force_login(self.admin)
        changed = self.api.patch(self.api_url('detail', self.parent), {'assigned_to': self.other.pk}, format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertTrue(AuditLog.objects.filter(resource='task_management.task', object_id=str(self.parent.pk),
                                                action='reassigned', actor=self.admin.username).exists())

        self.api.force_login(self.owner)
        self.assertEqual(self.api.delete(self.api_url('detail', child)).status_code, 404)
        self.api.force_login(self.other)
        edited = self.api.patch(self.api_url('detail', child), {'title': 'Review the count'}, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(self.api.delete(self.api_url('detail', child)).status_code, 204)
        events = AuditLog.objects.filter(resource='task_management.task', object_id=str(child.pk))
        self.assertTrue(visible_logs(events, self.other).filter(action='archived', actor=self.other.username).exists())
        self.assertFalse(visible_logs(events, self.owner).exists())
        child.refresh_from_db()
        self.assertIsNotNone(child.archived_at)
        self.assertEqual(child.modified_by, self.other.username)

    def test_global_subtask_grant_and_archive_guard(self):
        child = self.create_child(self.coordinator, self.parent, self.other)
        self.assertEqual(self.api.delete(self.api_url('detail', self.parent)).status_code, 403)
        self.api.force_login(self.admin)
        self.assertEqual(self.api.delete(self.api_url('detail', self.parent)).status_code, 409)
        self.assertEqual(self.api.delete(self.api_url('detail', child)).status_code, 204)
        self.assertEqual(self.api.delete(self.api_url('detail', self.parent)).status_code, 204)

    def test_open_subtasks_warning_and_confirmation(self):
        child = self.create_child(self.owner, self.parent, self.assignee, task_status=self.declined)
        url = self.api_url('change-status', self.parent)
        pending = self.api.post(url, {'status': self.done.pk}, format='json')
        self.assertEqual(pending.status_code, 400)
        self.assertEqual(pending.json()['code'], 'confirmation_required')
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.status_id, self.open.pk)
        confirmed = self.api.post(url, {'status': self.done.pk, 'confirm_open_subtasks': True}, format='json')
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        child.refresh_from_db()
        self.assertEqual(child.status_id, self.declined.pk)

    def test_groups_and_web_workflow_respect_visibility(self):
        child = self.create_child(self.owner, self.parent, self.assignee, group='operations', task_status=self.declined)
        self.api.force_login(self.assignee)
        groups = self.api.get(self.api_url('groups'))
        self.assertEqual(groups.data['results'], [{'name': 'operations', 'task_count': 1}])
        self.assertContains(self.api.get(reverse('task_management:groups') + '?group=Operations'), child.title)
        self.assertNotContains(self.api.get(reverse('task_management:detail', args=[child.pk])), self.parent.title)

        self.api.force_login(self.owner)
        groups = self.api.get(self.api_url('groups'))
        self.assertEqual(groups.data['results'], [{'name': 'Operations', 'task_count': 2}])
        detail = self.api.get(reverse('task_management:detail', args=[self.parent.pk]))
        self.assertContains(detail, '0 of 1 subtasks complete')
        url = reverse('task_management:change-status', args=[self.parent.pk])
        self.assertContains(self.api.post(url, {'status': self.done.pk}), 'This task has open subtasks.')
        self.assertRedirects(self.api.post(url, {'status': self.done.pk, 'confirm_open_subtasks': 'on'}),
                             reverse('task_management:detail', args=[self.parent.pk]))

    def test_statuses_are_configurable_and_required_for_new_tasks(self):
        self.api.force_login(self.admin)
        status_list = reverse('task_management:status-list')
        status_list_page = self.api.get(status_list)
        for action, route in (
            ('view', 'task_management:status-detail'),
            ('edit', 'task_management:edit-status'),
            ('delete', 'task_management_api:status-detail'),
        ):
            self.assertContains(status_list_page, f'data-{action}-url-template="{reverse(route, args=[0])}"')
        self.assertContains(status_list_page, 'data-catalog-delete-dialog')
        added = self.api.post(reverse('task_management:add-status'),
                              {'name': 'Verified', 'description': 'Reviewed by the lead.',
                               'is_complete': 'on', 'is_active': 'on'})
        self.assertRedirects(added, status_list)
        verified = TaskStatus.objects.get(name='Verified')
        self.assertEqual(verified.code, 'verified')
        detail = reverse('task_management:status-detail', args=[verified.pk])
        self.assertContains(self.api.get(detail), 'Reviewed by the lead.')
        url = reverse('task_management:add')
        self.assertContains(self.api.post(url, {'title': 'New task', 'status': verified.pk}), 'This field is required.')
        created = self.api.post(url, {'title': 'New task', 'status': verified.pk, 'assigned_to': self.owner.pk})
        task = Task.objects.get(title='New task')
        self.assertRedirects(created, reverse('task_management:detail', args=[task.pk]))
        self.assertEqual(task.assigned_to_id, self.owner.pk)
        self.assertTrue(task.status.is_complete)
        rejected = self.api.post(detail, follow=True)
        self.assertContains(rejected, 'This status is in use.')
        self.assertTrue(TaskStatus.objects.filter(pk=verified.pk).exists())

        edit_url = reverse('task_management:edit-status', args=[verified.pk])
        edited = self.api.post(edit_url, {'name': 'Approved', 'description': 'Approved by the lead.', 'code': 'changed'})
        self.assertRedirects(edited, status_list)
        verified.refresh_from_db()
        self.assertEqual((verified.name, verified.code), ('Approved', 'verified'))
        self.assertEqual(verified.modified_by, self.admin.username)
        self.assertFalse(verified.is_active)
        self.assertTrue(verified.is_complete)
        unused = TaskStatus.objects.create(name='Unused', code='unused', position=verified.position + 1)
        self.assertRedirects(self.api.post(reverse('task_management:status-detail', args=[unused.pk])), status_list)
        self.assertFalse(TaskStatus.objects.filter(pk=unused.pk).exists())

    def test_status_api_crud_requires_management_permissions(self):
        url = self.api_url('statuses')
        managed_url = f'{url}?include_inactive=1'
        self.api.force_login(self.other)
        self.assertEqual(self.api.get(url).status_code, 200)
        self.assertEqual(self.api.get(managed_url).status_code, 403)
        self.assertEqual(self.api.post(url, {'name': 'On hold'}, format='json').status_code, 403)

        self.other.user_permissions.add(Permission.objects.get(
            content_type__app_label='task_management', codename='view_taskstatus',
        ))
        list_page = self.api.get(reverse('task_management:status-list'))
        self.assertContains(list_page, f'data-view-url-template="{reverse("task_management:status-detail", args=[0])}"')
        self.assertContains(list_page, 'data-edit-url-template=""')
        self.assertNotContains(list_page, 'data-catalog-delete-dialog')

        role = Group.objects.create(name='Task status manager')
        role.permissions.set(Permission.objects.filter(
            content_type__app_label='task_management', content_type__model='taskstatus',
        ))
        self.other.groups.add(role)
        data = {'name': 'On hold', 'code': 'on-hold', 'description': 'Waiting for approval', 'is_active': False}
        created = self.api.post(url, data, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        response_status = created.data['task_status']
        self.assertEqual(response_status['create_by'], self.other.username)
        custom_id = response_status['id']
        statuses = self.api.get(managed_url).data['results']
        self.assertIn(custom_id, [item['id'] for item in statuses])
        self.assertNotIn(custom_id, [item['id'] for item in self.api.get(url).data['results']])

        detail = reverse('task_management_api:status-detail', args=[custom_id])
        self.assertEqual(self.api.get(detail).data['description'], 'Waiting for approval')
        edited = self.api.patch(detail, {'name': 'Waiting', 'is_active': True}, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data['code'], 'on-hold')
        self.assertEqual(self.api.patch(detail, {'code': 'changed'}, format='json').status_code, 400)
        self.assertEqual(self.api.patch(detail, {'is_complete': True}, format='json').status_code, 400)
        used_status = reverse('task_management_api:status-detail', args=[self.open.pk])
        self.assertEqual(self.api.delete(used_status).status_code, 409)
        self.assertEqual(self.api.delete(detail).status_code, 204)
        self.assertEqual(self.api.get(detail).status_code, 404)

    def test_task_status_position_is_enforced_on_create_and_both_move_endpoints(self):
        child = self.create_child(self.owner, self.parent, self.assignee, title='Check stock figures')
        parent_url = self.api_url('change-status', self.parent)
        blocked = self.api.post(parent_url, {'status': self.done.pk, 'confirm_open_subtasks': True}, format='json')
        self.assertEqual(blocked.status_code, 400)
        self.assertIn(child.title, blocked.data['errors']['status'][0])
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.status_id, self.open.pk)

        self.api.force_login(self.assignee)
        jumped = self.api.post(self.api_url('change-status', child), {'status': self.declined.pk}, format='json')
        self.assertEqual(jumped.status_code, 200, jumped.data)
        self.api.force_login(self.owner)
        advanced = self.api.post(parent_url, {'status': self.progress.pk}, format='json')
        self.assertEqual(advanced.status_code, 200, advanced.data)
        behind = self.api.patch(self.api_url('detail', child), {'title': 'Changed', 'status': self.open.pk}, format='json')
        self.assertEqual(behind.status_code, 400)
        self.assertIn('status', behind.data['errors'])
        child.refresh_from_db()
        self.assertEqual((child.title, child.status_id), ('Check stock figures', self.declined.pk))
        bad_subtask = self.api.post(self.api_url('subtasks', self.parent), {
            'title': 'Starts too early', 'assigned_to': self.assignee.pk, 'status': self.open.pk,
        }, format='json')
        self.assertEqual(bad_subtask.status_code, 400)
        self.assertIn('status', bad_subtask.data['errors'])
        allowed = self.create_child(self.owner, self.parent, self.assignee, task_status=self.progress)
        grandchild = self.create_child(self.assignee, child, self.other, task_status=self.declined)
        self.api.force_login(self.other)
        nested = self.api.post(self.api_url('change-status', grandchild), {'status': self.done.pk}, format='json')
        self.assertEqual(nested.status_code, 400)
        self.assertIn('status', nested.data['errors'])
        self.assertEqual(allowed.status_id, self.progress.pk)

    def test_board_and_status_configuration_use_the_same_positions(self):
        child = self.create_child(self.owner, self.parent, self.assignee, task_status=self.progress)
        self.api.force_login(self.admin)
        board = self.api.get(reverse('task_management:list'))
        columns = board.context['columns']
        self.assertEqual([column['status'].position for column in columns], [1, 2, 3, 4])
        self.assertEqual([card['task'].pk for card in columns[1]['cards']], [child.pk])
        self.assertContains(board, f'data-status-url="{self.api_url("change-status", child)}"')
        options = columns[0]['cards'][0]['options']
        self.assertEqual([item['status'].position for item in options if item['disabled']], [3, 4])
        positions = self.api_url('statuses')
        self.assertEqual(self.api.post(positions, {'name': 'Invalid', 'position': 0}, format='json').status_code, 400)
        self.assertEqual(self.api.post(positions, {'name': 'Duplicate', 'position': 1}, format='json').status_code, 400)
        detail = reverse('task_management_api:status-detail', args=[self.open.pk])
        blocked = self.api.patch(detail, {'position': 10}, format='json')
        self.assertEqual(blocked.status_code, 400)
        self.assertIn('position', blocked.data['errors'])
        self.open.refresh_from_db()
        self.assertEqual(self.open.position, 1)
        self.assertEqual(self.api.patch(detail, {'name': 'Ready'}, format='json').status_code, 200)

    def test_responsibility_list_uses_the_board_with_assignee_identity_and_permissions(self):
        profile = Account.objects.create(
            user=self.assignee, full_name='Sample Assignee', image='profile_pictures/fixture.png',
        )
        child = self.create_child(self.owner, self.parent, self.assignee, task_status=self.progress)
        self.assertEqual((child.create_by, child.modified_by), (self.owner.username, self.owner.username))

        self.api.force_login(self.assignee)
        page = self.api.get(reverse('task_management:responsibility'))
        self.assertTemplateUsed(page, 'task_management/board.html')
        self.assertContains(page, '<h1 class="page-title">Responsibility list</h1>', html=True)
        self.assertContains(page, f'data-task-card="{child.pk}"')
        self.assertContains(page, f'data-status-url="{self.api_url("change-status", child)}"')
        self.assertContains(page, f'src="{profile.image.url}"')
        self.assertContains(page, 'class="task-card-assignee-username">assignee</div>')
        self.assertNotContains(page, self.parent.title)
        self.assertNotContains(page, f'aria-label="Edit {child.title}"')
        moved = self.api.post(self.api_url('change-status', child), {'status': self.done.pk}, format='json')
        self.assertEqual(moved.status_code, 200, moved.data)
        child.refresh_from_db()
        self.assertEqual((child.create_by, child.modified_by), (self.owner.username, self.assignee.username))
        self.assertEqual(child.status_id, self.done.pk)

        self.api.force_login(self.admin)
        main = self.api.get(reverse('task_management:list'))
        self.assertContains(main, f'src="{profile.image.url}"')
        self.assertContains(main, 'class="task-card-assignee-name">owner</div>')
        self.assertContains(main, '<span>O</span>', html=True)

    def test_task_sidebar_highlights_the_selected_submenu(self):
        self.api.force_login(self.admin)
        for route in ('list', 'responsibility', 'groups', 'add', 'status-list'):
            with self.subTest(route=route):
                url = reverse(f'task_management:{route}')
                page = self.api.get(url)
                self.assertContains(page, f'href="{url}" aria-current="page"')
                self.assertContains(page, 'class="sidebar-sub-link is-current"', count=1)

        status_detail = self.api.get(reverse('task_management:status-detail', args=[self.open.pk]))
        status_list = reverse('task_management:status-list')
        self.assertContains(status_detail, f'href="{status_list}" aria-current="location"')

    def test_task_list_role_controls_top_level_crud(self):
        role = Group.objects.create(name='Task manager')
        role.permissions.set(Permission.objects.filter(
            content_type__app_label='task_management', codename__in=['view_task', 'add_task', 'change_task', 'delete_task'],
        ))
        self.other.groups.add(role)
        self.api.force_login(self.other)
        self.assertEqual(self.api.options(self.api_url('list')).status_code, 200)
        response = self.api.get(self.api_url('list'))
        self.assertEqual([row['id'] for row in response.data['results']], [self.parent.pk])
        created = self.api.post(self.api_url('list'), {
            'title': 'Confirm stock balances', 'assigned_to': self.assignee.pk, 'status': self.open.pk,
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        task = Task.objects.get(pk=created.data['id'])
        detail = self.api_url('detail', task)
        completed = self.api.patch(detail, {'status': self.done.pk}, format='json')
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertTrue(completed.data['is_complete'])
        self.assertEqual(self.api.delete(detail).status_code, 204)
