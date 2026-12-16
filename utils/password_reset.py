"""Security audit P1.6 (H4): password reset requests that reveal nothing.

Forgot-password used to answer "User not exist" for an unknown email or muID
and sent the email inside the request (SMTP, about 1-2 s), so both the text
and the delay told a stranger who has an account. Nothing limited how many
emails one account could be sent.

Now every request gets the same answer, the email goes out through Celery
after the response, and one account gets at most RESET_EMAILS_PER_HOUR reset
emails an hour. Used by the main and the Launchpad forgot-password views.
"""
import logging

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


def queue_reset_email(context: dict, subject: str, template: list[str], *, kind: str, account_id) -> None:
    """Send the reset email from the Celery worker once the request's
    transaction commits, so the answer takes the same time whether or not the
    account exists. If the queue is down the request still gets the generic
    answer; the failure is logged (without the email or the token)."""
    from mu_celery.task import send_email

    payload = {k: str(v) if v is not None else None for k, v in context.items()}

    def _enqueue():
        try:
            send_email.delay(payload, subject, list(template))
        except Exception as exc:
            security_log.error(
                "password_reset_mail_queue_failed kind=%s account=%s error=%s",
                kind, account_id, type(exc).__name__,
            )

    transaction.on_commit(_enqueue)
