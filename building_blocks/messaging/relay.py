"""The outbox relay: committed outbox rows to the broker, at least once (issue 0061, ADR-005).

relay_once() runs three steps, and `manage.py outbox_relay` runs it in a loop:

1. **Claim.** In one transaction, lock up to ``batch`` due rows with ``SELECT … FOR UPDATE SKIP
   LOCKED``, oldest id first, and set their ``claimed_until`` to CLAIM from now; then commit. A row
   is due while ``published_at`` is null and ``claimed_until`` is null or past. SKIP LOCKED makes
   several relays safe: one never waits for, or takes, the rows another is claiming, and a
   committed claim keeps the rows from every other relay until it expires. Each claim adds 1 to
   ``attempts``.
2. **Send.** Each row goes to the broker outside any transaction, so no row lock is held while
   the broker is slow: the dispatch task (building_blocks/messaging/dispatch.py) with the
   envelope, on the queue queue_for() names. A row whose send fails stays claimed and unmarked,
   so any relay sends it again once the claim expires. Sending stops early when ``stop()`` says
   so, when the claim is about to expire (another relay could take the rows), or after
   MAX_FAILED_SENDS failures in a row (the broker is down). The rows not sent wait for their
   claim to expire. The deadline is CLAIM_MARGIN before the rows' ``claimed_until``, and a send
   can't outlast the margin: it goes over the relay's own broker connection, on which every wait
   is bounded (broker_connection, SEND_RETRY_POLICY), so a hung broker fails a send in seconds.
3. **Mark.** ``published_at`` is set on the rows that were sent, and only on those.

A crash between a send and its mark sends that row again: delivery is at least once, and
consumers deduplicate by event id (issue 0062). Nothing is ever dropped: a row that keeps
failing is tried again every CLAIM, and the outbox lag (outbox_lag_seconds) shows it.
"""

import logging
import threading
import time
from collections.abc import Callable
from datetime import timedelta

from django.db import connection
from django.db.models import F, Q

from building_blocks import clock
from building_blocks.messaging.models import OutboxEvent
from building_blocks.persistence.command import command

logger = logging.getLogger(__name__)

OWNER = "building_blocks"
DEFAULT_BATCH = 200
CLAIM = timedelta(seconds=60)
# Sending stops this long before the claim expires, so no row is sent after another relay could
# have claimed it.
CLAIM_MARGIN = timedelta(seconds=10)
MAX_FAILED_SENDS = 3
# Every wait on the broker in the relay's process: connecting, and each reply.
BROKER_TIMEOUT_SECONDS = 2.0
# One retry, half a second after the first try fails.
SEND_RETRY_POLICY = {"max_retries": 1, "interval_start": 0.5, "interval_step": 0, "interval_max": 0.5}
# The longest one send can take: each try may wait to connect and then for a reply. It must fit
# inside CLAIM_MARGIN, so a send that starts before the deadline ends before the claim does.
_SEND_TRIES = 1 + SEND_RETRY_POLICY["max_retries"]
LONGEST_SEND_SECONDS = _SEND_TRIES * 2 * BROKER_TIMEOUT_SECONDS + SEND_RETRY_POLICY["interval_max"]


class InTransaction(RuntimeError):
    """relay_once() inside transaction.atomic(): its claim would not commit before the send, so
    the row locks would be held while sending. A programming error."""


def broker_connection(url: str | None = None):
    """A broker connection on which every wait is bounded by BROKER_TIMEOUT_SECONDS.

    Celery's pooled connections let a publish to a hung Redis wait forever. The project's broker
    settings apply, with these bounds on top; ``url`` replaces the broker URL (for tests)."""
    from building_blocks.messaging.dispatch import dispatch

    return dispatch.app.connection_for_write(
        url,
        connect_timeout=BROKER_TIMEOUT_SECONDS,
        transport_options={"socket_timeout": BROKER_TIMEOUT_SECONDS, "socket_connect_timeout": BROKER_TIMEOUT_SECONDS},
    )


# Each thread's broker connection, made on its first send and dropped after a failed one.
_broker = threading.local()


def send_to_broker(row: OutboxEvent) -> None:
    """Send one row's envelope to the dispatch task, on the queue mapped for its type."""
    from building_blocks.messaging.dispatch import dispatch, queue_for

    send_bounded(dispatch, args=(row.envelope,), queue=queue_for(row.type))


def send_bounded(task, *, args, kwargs=None, **options) -> None:
    """Send a task over this thread's bounded broker connection, with SEND_RETRY_POLICY: a hung
    broker fails the send within LONGEST_SEND_SECONDS. A failed send drops the connection, and the
    next one connects afresh. The relay and safe_enqueue (building_blocks/tasks.py) send this way."""
    connection = getattr(_broker, "connection", None)
    if connection is None:
        connection = _broker.connection = broker_connection()
    try:
        task.apply_async(args=args, kwargs=kwargs, retry_policy=SEND_RETRY_POLICY, connection=connection, **options)
    except Exception:
        _broker.connection = None
        connection.release()
        raise


def relay_once(
    batch: int = DEFAULT_BATCH,
    *,
    send: Callable[[OutboxEvent], None] = send_to_broker,
    stop: Callable[[], bool] | None = None,
) -> int:
    """Claim, send and mark up to ``batch`` due rows (module docstring). Returns how many were sent."""
    if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1:
        raise ValueError(f"batch is a whole number of rows, at least 1, not {batch!r}.")
    if connection.in_atomic_block:
        raise InTransaction("relay_once must run outside transaction.atomic(), or its row locks last through the send.")
    rows = _claim(batch)
    if not rows:
        return 0
    # From the claim's own expiry, not from now: the claim's database work counts against it.
    claim_left = min(row.claimed_until for row in rows) - clock.now()
    deadline = time.monotonic() + (claim_left - CLAIM_MARGIN).total_seconds()
    sent, failed_in_a_row = [], 0
    for row in rows:
        if (stop is not None and stop()) or time.monotonic() >= deadline:
            break
        try:
            send(row)
        except Exception:
            failed_in_a_row += 1
            logger.exception(
                "outbox event %s (%s) wasn't sent, attempt %s: it is sent again when its claim expires",
                row.event_id,
                row.type,
                row.attempts,
                extra={"event_id": row.event_id, "event_type": row.type, "attempts": row.attempts},
            )
            if failed_in_a_row >= MAX_FAILED_SENDS:
                break
            continue
        failed_in_a_row = 0
        sent.append(row.id)
    if sent:
        _mark(sent)
    return len(sent)


@command(OWNER)
def _claim(batch: int) -> list[OutboxEvent]:
    now = clock.now()
    rows = list(
        OutboxEvent.objects.select_for_update(skip_locked=True)
        .filter(Q(claimed_until__isnull=True) | Q(claimed_until__lt=now), published_at__isnull=True)
        .order_by("id")[:batch]
    )
    if rows:
        OutboxEvent.objects.filter(id__in=[row.id for row in rows]).update(
            claimed_until=now + CLAIM, attempts=F("attempts") + 1
        )
        for row in rows:
            row.claimed_until, row.attempts = now + CLAIM, row.attempts + 1
    return rows


@command(OWNER)
def _mark(ids: list[int]) -> None:
    OutboxEvent.objects.filter(id__in=ids, published_at__isnull=True).update(published_at=clock.now())


def outbox_lag_seconds() -> float:
    """Seconds since the unpublished event inserted first (the lowest id) occurred: how far behind
    the relay is. 0 when every event is published.

    The lowest id is one index entry away; MIN(occurred_at) would sort the whole backlog."""
    oldest = (
        OutboxEvent.objects.filter(published_at__isnull=True)
        .order_by("id")
        .values_list("occurred_at", flat=True)
        .first()
    )
    return 0.0 if oldest is None else max(0.0, (clock.now() - oldest).total_seconds())
