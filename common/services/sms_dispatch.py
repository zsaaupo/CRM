"""Persist and process manually requested SMS deliveries."""
import logging
from datetime import timedelta
from functools import partial
from threading import Thread

from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections, transaction
from django.db.models import F
from django.utils import timezone

from account.permissions import lock_user_access
from common.models import SmsDispatch, SmsDispatchRecipient
from .sms_gateways import SMSGatewayError, configured_default_sms_gateway, send_sms


SEND_SMS = ('common.add_smsdispatch',)
VIEW_SMS_TEMPLATES = ('common.view_smstemplate',)
SEARCH_SMS_CUSTOMERS = (*SEND_SMS, 'people.view_party')

MAX_RECIPIENTS = 25
MAX_ATTEMPTS = 3
CLAIM_TIMEOUT = timedelta(minutes=15)
logger = logging.getLogger(__name__)


@transaction.atomic
def queue_sms(actor, request_id, message, phones):
    lock_user_access([actor.pk])
    dispatch = SmsDispatch.objects.filter(pk=request_id).first()
    if dispatch is None:
        gateway = configured_default_sms_gateway()
        if gateway is None:
            raise ValidationError('Configure a default SMS gateway before sending.')
        dispatch, created = SmsDispatch.objects.get_or_create(
            pk=request_id, defaults={'requested_by': actor, 'gateway': gateway, 'message': message},
        )
        if created:
            SmsDispatchRecipient.objects.bulk_create([
                SmsDispatchRecipient(dispatch=dispatch, phone=phone) for phone in phones
            ])
            transaction.on_commit(partial(start_sms_dispatch, dispatch.pk))
            return dispatch

    if (dispatch.requested_by_id != actor.pk or dispatch.message != message
            or set(dispatch.recipients.values_list('phone', flat=True)) != set(phones)):
        raise ValidationError('This form was already submitted. Open a new SMS draft to send a different message.')
    return dispatch


def process_queued_sms(*, dispatch_id=None, limit=50):
    """Claim each ready recipient once before contacting its saved gateway."""
    now = timezone.now()
    status = SmsDispatchRecipient.Status
    rows = SmsDispatchRecipient.objects.all()
    if dispatch_id is not None:
        rows = rows.filter(dispatch_id=dispatch_id)

    rows.filter(status=status.SENDING, claimed_at__lt=now - CLAIM_TIMEOUT).update(status=status.UNKNOWN)
    ready = rows.filter(status=status.QUEUED, available_at__lte=now)
    batch = ready.select_related('dispatch__gateway').order_by('available_at', 'pk')[:limit]
    processed = 0
    for row in list(batch):
        current = rows.filter(pk=row.pk)
        claimed = current.filter(status=status.QUEUED, available_at__lte=now).update(
            status=status.SENDING, attempts=F('attempts') + 1, claimed_at=timezone.now(),
        )
        if not claimed:
            continue

        changes = _submit_recipient(row)
        current.filter(status=status.SENDING).update(**changes)
        processed += 1
    return processed


def _submit_recipient(row):
    status = SmsDispatchRecipient.Status
    try:
        result = send_sms(row.phone, row.dispatch.message, purpose='manual_sms', gateway=row.dispatch.gateway)
        return {'status': status.ACCEPTED, 'delivery_log_id': result['log_id']}
    except SMSGatewayError as exc:
        attempt = row.attempts + 1
        changes = {'status': status.FAILED, 'delivery_log_id': exc.log_id}
        if exc.code == 'http_429' and attempt < MAX_ATTEMPTS:
            changes.update(status=status.QUEUED, available_at=timezone.now() + timedelta(seconds=30 * attempt))
        elif exc.code in ('connection_error', 'internal_error', 'invalid_response') or exc.code.startswith('http_5'):
            # A request can reach the provider before a connection or server error.
            changes['status'] = status.UNKNOWN
        return changes
    except Exception:
        logger.warning('Could not record the SMS outcome for queue entry %s.', row.pk)
        return {'status': status.UNKNOWN}


def _process_sms_in_thread(dispatch_id):
    close_old_connections()
    try:
        process_queued_sms(dispatch_id=dispatch_id)
    except Exception:
        logger.warning('SMS dispatch %s could not be processed in the background.', dispatch_id)
    finally:
        connections.close_all()


def start_sms_dispatch(dispatch_id):
    try:
        Thread(target=_process_sms_in_thread, args=(dispatch_id,), name='manual-sms', daemon=True).start()
    except RuntimeError:
        logger.warning('SMS dispatch %s remains queued for the worker.', dispatch_id)
