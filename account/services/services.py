from datetime import timedelta
from functools import partial

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from account.models import Account
from account.permissions import (
    check_assignment_target,
    check_role_permission_target,
    check_user_edit_target,
    lock_user_access,
)
from account.serializers import EditUserSerializer, GroupPermissionsSerializer
from account.utils import generate_otp, otp_matches
from common.services.sms_gateways import normalize_phone_number, sms_gateway_is_configured, thread_send_sms
from warehouse.services import check_user_role_assignment, lock_assignment_write
from warehouse.models import RoleWarehouseAccess
from warehouse.serializers import RoleWarehouseAccessSerializer

from .emails import thread_send_email


User = get_user_model()
OTP_LIFETIME = timedelta(minutes=10)


def create_active_user(*, email, password, **profile):
    try:
        with transaction.atomic():
            user = User.objects.create_user(username=email, email=email, password=password, is_active=True)
            return Account.objects.create(user=user, email=email, **profile)
    except IntegrityError as exc:
        if User.objects.filter(username__iexact=email).exists():
            raise ValidationError({'email': 'An account with this email already exists.'}) from exc
        raise


def editable_account(actor, user):
    check_user_edit_target(actor, user)
    return Account.objects.filter(user=user).first() or Account(
        user=user, full_name=user.get_full_name() or user.get_username(),
        email=user.email or user.get_username(), phone_number='',
    )


@transaction.atomic
def update_user_profile(actor, user_id, data):
    lock_user_access([actor.pk, user_id])
    user = get_object_or_404(User.objects.select_for_update(), pk=user_id)
    account = editable_account(actor, user)
    serializer = EditUserSerializer(account, data=data, partial=True, context={'target_user': user})
    serializer.is_valid(raise_exception=True)
    email = serializer.validated_data.get('email')
    if email is not None:
        user.username = user.email = email
        user.save(update_fields=['username', 'email'])
    audit = {'modified_by': actor.get_username()}
    if account.pk is None:
        audit['create_by'] = audit['modified_by']
    return serializer.save(**audit)


@transaction.atomic
def assign_user_role(actor, user_id, serializer):
    """Check the locked target before resolving the group for a user-specific update."""
    lock_user_access([actor.pk, user_id])
    user = get_object_or_404(User.objects.select_for_update(), pk=user_id)
    check_assignment_target(actor, user)
    serializer.is_valid(raise_exception=True)
    group = serializer.validated_data['group']
    check_user_role_assignment(actor, user, group)
    user.groups.set([group])
    return user, group


@transaction.atomic
def update_role_settings(actor, role_id, data):
    lock_user_access([actor.pk])
    settings = GroupPermissionsSerializer(data=data)
    settings.is_valid(raise_exception=True)
    warehouse_access = settings.validated_data.get('warehouse_access')
    if warehouse_access is not None:
        existing = RoleWarehouseAccess.objects.filter(role_id=role_id).first()
        lock_assignment_write(actor, role_id, existing.pk if existing else None)

    group = get_object_or_404(Group.objects.select_for_update(), pk=role_id)
    check_role_permission_target(actor, group)
    assignment = None
    if warehouse_access is not None:
        existing = RoleWarehouseAccess.objects.filter(role=group).first()
        serializer = RoleWarehouseAccessSerializer(
            existing, data={**warehouse_access, 'role': group.pk}, context={'actor': actor},
        )
        if not serializer.is_valid():
            raise ValidationError({'warehouse_access': serializer.errors})
        audit = {'modified_by': actor.get_username()}
        if existing is None:
            audit['create_by'] = audit['modified_by']
        assignment = serializer.save(**audit)
    group.permissions.set(settings.validated_data['permissions'])
    return group, assignment


def register_user(*, email, password, full_name, phone_number='', otp_channel=Account.OTPChannel.EMAIL):
    if otp_channel == Account.OTPChannel.SMS:
        if not sms_gateway_is_configured():
            raise ValidationError({'otp_channel': 'SMS verification is unavailable because no default SMS gateway is configured.'})
        try:
            phone_number = normalize_phone_number(phone_number)
        except ValueError as exc:
            raise ValidationError({'phone_number': str(exc)}) from exc
    try:
        with transaction.atomic():
            user = User.objects.create_user(username=email, password=password, is_active=False)
            otp = generate_otp()
            account = Account.objects.create(
                user=user, full_name=full_name, email=email, phone_number=phone_number,
                otp=otp, otp_expires_at=timezone.now() + OTP_LIFETIME, otp_channel=otp_channel,
            )
            _queue_signup_otp(account, otp)
            return account
    except IntegrityError as exc:
        if User.objects.filter(username=email).exists():
            raise ValidationError({'email': 'An account with this email already exists.'}) from exc
        raise


def _queue_signup_otp(account, otp):
    if account.otp_channel == Account.OTPChannel.SMS:
        message = f'Your eManager verification code is {otp}. It expires in 10 minutes. Do not share it.'
        transaction.on_commit(partial(thread_send_sms, account.phone_number, message, purpose='signup_otp'))
        return
    body = (
        f'Your verification code is: {otp}\n\n'
        'This code expires in 10 minutes.\n'
        'If you did not request this signup, you can ignore this email.'
    )
    transaction.on_commit(partial(
        thread_send_email, account.email, 'Verify your eManager account', body,
    ))


@transaction.atomic
def verify_signup_otp(email, otp):
    account = (
        Account.objects.select_for_update()
        .select_related('user')
        .filter(user__username=email, email__iexact=email)
        .first()
    )
    now = timezone.now()
    if (
        account is not None
        and not account.user.is_active
        and account.otp
        and account.otp_expires_at is not None
        and account.otp_expires_at > now
        and otp_matches(otp, account.otp)
    ):
        consumed = Account.objects.filter(
            pk=account.pk, otp=account.otp, otp_expires_at__gt=now,
        ).update(otp=None, otp_expires_at=None, updated_at=now)
        if consumed:
            account.user.is_active = True
            account.user.save(update_fields=['is_active'])
            return
    raise ValidationError({'otp': 'Invalid or expired verification code.'})


@transaction.atomic
def resend_signup_otp(email):
    account = (
        Account.objects.select_for_update()
        .select_related('user')
        .filter(user__username=email, email__iexact=email, user__is_active=False)
        .first()
    )
    if account is None:
        raise ValidationError({'email': 'No pending verification found for this email.'})
    if account.otp_channel == Account.OTPChannel.SMS and not sms_gateway_is_configured():
        raise ValidationError({'otp_channel': 'SMS verification is unavailable because no default SMS gateway is configured.'})

    otp = generate_otp()
    while otp_matches(otp, account.otp):
        otp = generate_otp()

    account.otp = otp
    account.otp_expires_at = timezone.now() + OTP_LIFETIME
    account.save(update_fields=['otp', 'otp_expires_at', 'updated_at'])
    _queue_signup_otp(account, otp)
    return account.otp_channel
