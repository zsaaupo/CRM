import logging
from threading import Thread

from common.services.mail_settings import send_mail as common_send_mail


logger = logging.getLogger(__name__)


def send_mail(to, subject, body):
    """Send plain-text and escaped HTML content through common's mail configuration."""
    return common_send_mail(to, subject, body)


def _send_mail_in_background(to, subject, body):
    try:
        if send_mail(to, subject, body) != 1:
            logger.error('The mail backend did not accept the signup verification email.')
    except Exception:
        # Thread failures cannot be returned to the completed signup request.
        logger.exception('Could not send the signup verification email.')


def thread_send_email(to, subject, body):
    """Start a best-effort email thread; call this only after a database commit."""
    try:
        Thread(
            target=_send_mail_in_background,
            args=(to, subject, body),
            name='signup-email',
            daemon=True,
        ).start()
    except RuntimeError:
        logger.exception('Could not start the signup email thread.')
