from django.contrib.auth import authenticate, get_user_model, login as auth_login, logout as auth_logout
from django.contrib.auth.models import Group, Permission
from django.db import IntegrityError, OperationalError, transaction
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView, ListCreateAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.error_response import error_response
from common.views import BaseAPIMixin, BaseDetailAPIView, BaseListAPIView
from warehouse.serializers import RoleWarehouseAccessSerializer

from .models import Account
from .permissions import ACCESS_RULES
from .serializers import (
    AccountSerializer,
    AddUserSerializer,
    EditUserSerializer,
    AssignGroupSerializer,
    GroupDetailSerializer,
    GroupListSerializer,
    GroupPermissionsSerializer,
    LoginSerializer,
    PermissionListSerializer,
    ResendOTPSerializer,
    SignUpSerializer,
    UserListSerializer,
    UserGroupsSerializer,
    VerifyOTPSerializer,
)
from .services import services


User = get_user_model()


@method_decorator(never_cache, name='dispatch')
@method_decorator(csrf_protect, name='dispatch')
class LoginAPIView(GenericAPIView):
    serializer_class = LoginSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, *args, **kwargs):
        return Response({'csrfToken': get_token(request)})

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        user = authenticate(
            request,
            username=data['email'],
            password=data['password'],
        )
        if user is None or not user.is_active:
            return error_response(status.HTTP_401_UNAUTHORIZED, code='invalid_credentials',
                                  message='Invalid email or password.')

        auth_login(request, user)
        account = Account.objects.filter(user=user).first()
        return Response(
            {
                'message': 'Logged in successfully.',
                'user': {'id': user.pk, 'email': data['email']},
                'account': AccountSerializer(account).data if account else None,
                # Django rotates the CSRF secret on login; use this for later POSTs.
                'csrfToken': get_token(request),
            },
            status=status.HTTP_200_OK,
        )


@method_decorator(never_cache, name='dispatch')
@method_decorator(csrf_protect, name='dispatch')
class LogoutAPIView(BaseAPIMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        auth_logout(request)
        return Response({'message': 'Logged out successfully.'}, status=status.HTTP_200_OK)


@method_decorator(never_cache, name='dispatch')
class AddUserAPIView(BaseAPIMixin, GenericAPIView):
    serializer_class = AddUserSerializer
    required_permissions = ACCESS_RULES['add_user']

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        data.pop('password_confirm')
        account = services.create_active_user(**data)

        return Response(
            {
                'message': 'User created successfully.',
                'account': AccountSerializer(account).data,
            },
            status=status.HTTP_201_CREATED,
        )


class UserListAPIView(BaseListAPIView):
    serializer_class = UserListSerializer
    required_permissions = ACCESS_RULES['view_users']
    queryset = User.objects.select_related('account').prefetch_related('groups')
    search_fields = [
        'username', 'email', 'account__full_name', 'account__email',
        'account__phone_number', 'account__designation',
    ]
    ordering = ['-date_joined', '-pk']


@method_decorator(never_cache, name='dispatch')
class EditUserAPIView(BaseAPIMixin, GenericAPIView):
    serializer_class = EditUserSerializer
    required_permissions = ACCESS_RULES['change_user']
    http_method_names = ['get', 'patch', 'head', 'options']
    queryset = User.objects.all()

    def get(self, request, *args, **kwargs):
        account = services.editable_account(request.user, self.get_object())
        return Response(AccountSerializer(account).data)

    def patch(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                account = services.update_user_profile(request.user, self.kwargs['pk'], request.data)
                result = AccountSerializer(account).data
        except IntegrityError as exc:
            raise ValidationError({'email': 'Could not save the user. This email may already be in use.'}) from exc
        return Response(result)


class PermissionListAPIView(BaseListAPIView):
    serializer_class = PermissionListSerializer
    required_permissions = ACCESS_RULES['view_permissions']
    pagination_class = None
    queryset = Permission.objects.select_related('content_type')
    search_fields = ()
    ordering = ['content_type__app_label', 'content_type__model', 'codename', 'pk']


@method_decorator(never_cache, name='dispatch')
class GroupListAPIView(BaseAPIMixin, ListCreateAPIView):
    serializer_class = GroupListSerializer
    required_permissions = {'GET': ACCESS_RULES['view_roles'], 'POST': ACCESS_RULES['add_role']}
    pagination_class = None
    queryset = Group.objects.prefetch_related('permissions').order_by('name', 'pk')

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return GroupDetailSerializer
        return super().get_serializer_class()

    def perform_create(self, serializer):
        try:
            with transaction.atomic():
                serializer.save()
        except IntegrityError as exc:
            if Group.objects.filter(name=serializer.validated_data['name']).exists():
                raise ValidationError({'name': 'A group with this name already exists.'}) from exc
            raise


class GroupDetailAPIView(BaseDetailAPIView):
    serializer_class = GroupDetailSerializer
    required_permissions = {
        'GET': ACCESS_RULES['view_roles'],
        'PATCH': ACCESS_RULES['change_role'],
        'DELETE': ACCESS_RULES['delete_role'],
    }
    http_method_names = ['get', 'patch', 'delete', 'head', 'options']
    queryset = Group.objects.prefetch_related('permissions')

    def perform_update(self, serializer):
        try:
            with transaction.atomic():
                serializer.save()
        except IntegrityError as exc:
            if Group.objects.filter(name=serializer.validated_data.get('name')).exclude(
                pk=serializer.instance.pk,
            ).exists():
                raise ValidationError({'name': 'A group with this name already exists.'}) from exc
            raise


@method_decorator(never_cache, name='dispatch')
class GroupPermissionsAPIView(BaseAPIMixin, GenericAPIView):
    serializer_class = GroupPermissionsSerializer
    required_permissions = ACCESS_RULES['manage_role_permissions']
    http_method_names = ['put', 'options']
    queryset = Group.objects.all()

    @transaction.atomic  # Roll back the write if building the response fails.
    def put(self, request, *args, **kwargs):
        group, assignment = services.update_role_settings(request.user, self.kwargs['pk'], request.data)
        result = GroupListSerializer(group).data
        if assignment is not None:
            result['warehouse_access'] = RoleWarehouseAccessSerializer(assignment).data
        return Response(result, status=status.HTTP_200_OK)

    def handle_exception(self, exc):
        if isinstance(exc, OperationalError) and ('locked' in str(exc).lower() or 'deadlock' in str(exc).lower()):
            from warehouse.services import WarehouseAccessBusy
            exc = WarehouseAccessBusy()
        elif isinstance(exc, IntegrityError):
            exc = ValidationError({'non_field_errors': ['Could not save role settings. Refresh and try again.']})
        return super().handle_exception(exc)


@method_decorator(never_cache, name='dispatch')
class UserGroupsAPIView(BaseAPIMixin, GenericAPIView):
    serializer_class = UserGroupsSerializer
    required_permissions = {'GET': ACCESS_RULES['view_users'], 'PUT': ACCESS_RULES['assign_role']}
    http_method_names = ['get', 'put', 'head', 'options']
    queryset = User.objects.all()

    def get(self, request, *args, **kwargs):
        user = self.get_object()
        return Response({
            'user_id': user.pk,
            'groups': list(user.groups.order_by('pk').values_list('pk', flat=True)),
        })

    def put(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        return self.assign_role(request.user, self.kwargs['pk'], serializer)

    def assign_role(self, actor, user_id, serializer):
        user, group = services.assign_user_role(actor, user_id, serializer)
        return Response({'user': user.pk, 'group': group.pk}, status=status.HTTP_200_OK)


@method_decorator(never_cache, name='dispatch')
class AssignGroupAPIView(UserGroupsAPIView):
    serializer_class = AssignGroupSerializer
    http_method_names = ['post', 'options']
    required_permissions = ACCESS_RULES['assign_role']

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self.assign_role(request.user, serializer.validated_data['user'], serializer)


class SignUpAPIView(GenericAPIView):
    serializer_class = SignUpSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        data.pop('password_confirm')
        account = services.register_user(**data)

        return Response(
            {
                'message': (
                    'Account created. We sent a verification code to your phone.'
                    if account.otp_channel == Account.OTPChannel.SMS
                    else 'Account created. We sent a verification code to your email.'
                ),
                'otp_channel': account.otp_channel,
                'account': AccountSerializer(account).data,
            },
            status=status.HTTP_201_CREATED,
        )


class VerifyOTPAPIView(GenericAPIView):
    serializer_class = VerifyOTPSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.verify_signup_otp(**serializer.validated_data)

        return Response(
            {'message': 'Account verified successfully. You can now log in.'},
            status=status.HTTP_200_OK,
        )


class ResendOTPAPIView(GenericAPIView):
    serializer_class = ResendOTPSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        otp_channel = services.resend_signup_otp(**serializer.validated_data)

        return Response(
            {
                'otp_channel': otp_channel,
                'message': (
                    'A new verification code is on its way to your phone.'
                    if otp_channel == Account.OTPChannel.SMS
                    else 'A new verification code is on its way to your email.'
                ),
            },
            status=status.HTTP_200_OK,
        )
