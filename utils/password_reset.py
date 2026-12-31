"""Security audit P1.6 (H4): password reset requests that reveal nothing.

Forgot-password used to answer "User not exist" for an unknown email or muID
and sent the email inside the request (SMTP, about 1-2 s), so both the text
and the delay told a stranger who has an account. Nothing limited how many
emails one account could be sent.

Now every request gets the same answer, the email is handed to Celery from a
background thread (the request never waits on the broker), and one account
gets at most RESET_EMAILS_PER_HOUR reset emails an hour. Used by the main
and the Launchpad forgot-password views.
"""
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.db import transaction

security_log = logging.getLogger("security")

RESET_SENT_MESSAGE = (
    "If an account exists for this email or μID, a password reset link has been sent."
)
LAUNCHPAD_RESET_SENT_MESSAGE = (
    "If an account with this email exists, a password reset link has been sent."
)
RESET_EMAILS_PER_HOUR = 3
# Longest email or muID we look up; anything longer is a bad request.
MAX_RESET_IDENTIFIER_LENGTH = 255
_WINDOW_SECONDS = 60 * 60


def _cap_key(kind, account_id):
    return f"pwreset:{kind}:{account_id}"


def allow_reset_email(kind: str, account_id) -> bool:
    """True while this account has had fewer than RESET_EMAILS_PER_HOUR reset
    emails in the current hour (a fixed window from its first request).

    Counted per account, not per IP: the same account reached by email or by
    muID counts once, and an attacker using many addresses still can't flood
    one inbox. If the cache is down the email is allowed (never block a real
    user's reset because of the cache), and the failure is logged.
    """
    key = _cap_key(kind, account_id)
    try:
        cache.add(key, 0, _WINDOW_SECONDS)
        count = cache.incr(key)
    except Exception as exc:  # cache outage: fail open
        security_log.warning(
            "password_reset_cap_unavailable kind=%s account=%s error=%s",
            kind, account_id, type(exc).__name__,
        )
        return True
    if count > RESET_EMAILS_PER_HOUR:
        security_log.warning("password_reset_capped kind=%s account=%s", kind, account_id)
        return False
    return True


# Reset emails handed to the broker from a background thread, so the request
# never waits on Redis. At most MAX_PENDING_RESET_MAILS wait at once; past
# that they are dropped and logged, so a flood while the broker hangs can't
# grow memory without limit. The pool's threads start on first use (after
# any worker fork).
MAX_PENDING_RESET_MAILS = 100
_publisher = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pwreset-mail")
_pending_lock = threading.Condition()
_pending = 0


def _release_slot():
    global _pending
    with _pending_lock:
        _pending -= 1
        _pending_lock.notify_all()


def wait_for_pending_reset_mail(timeout: float = 5.0) -> bool:
    """Block until every handed-off reset email has been published (or has
    failed). True if none is left. For tests and shutdown hooks."""
    with _pending_lock:
        return _pending_lock.wait_for(lambda: _pending == 0, timeout)


def queue_reset_email(context: dict, subject: str, template: list[str], *, kind: str, account_id) -> None:
    """Send the reset email through the Celery worker without making the
    request wait for it.

    Only real accounts get an email, so anything the request waits on here
    would show up as a slower answer and reveal the account. The commit hook
    (nothing is sent for a rolled-back request) only hands the email to a
    background thread; that thread publishes it to the broker. A slow or dead
    broker therefore costs the same as an unknown account: nothing. Failures
    are logged without the email or the token."""
    from mu_celery.task import send_email

    payload = {k: str(v) if v is not None else None for k, v in context.items()}
    template = list(template)

    def _publish():
        try:
            send_email.delay(payload, subject, template)
        except Exception as exc:
            security_log.error(
                "password_reset_mail_queue_failed kind=%s account=%s error=%s",
                kind, account_id, type(exc).__name__,
            )
        finally:
            _release_slot()

    def _hand_off():
        global _pending
        with _pending_lock:
            if _pending >= MAX_PENDING_RESET_MAILS:
                security_log.error(
                    "password_reset_mail_dropped kind=%s account=%s pending=%s",
                    kind, account_id, _pending,
                )
                return
            _pending += 1
        try:
            _publisher.submit(_publish)
        except Exception as exc:  # pool shut down (interpreter exiting)
            _release_slot()
            security_log.error(
                "password_reset_mail_queue_failed kind=%s account=%s error=%s",
                kind, account_id, type(exc).__name__,
            )

    transaction.on_commit(_hand_off)
