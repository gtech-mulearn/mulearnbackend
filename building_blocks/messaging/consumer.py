"""Consumers: one Celery task per consumer, each taking every delivery once (issue 0062, ADR-005).

    # modules/gamification/tasks.py: a module's consumers are in its tasks.py (04-module-rules.md)
    @subscribe(KarmaAwarded)                                        # registry.py
    @consumer("gamification.apply_karma_change", queue="projections")
    def on_karma_awarded(envelope: dict) -> None:
        progress.apply_karma_change(envelope)

The dispatch task (dispatch.py) sends each event to the consumers of its type, as
``consumers.<name>`` on the consumer's queue. Delivery is at least once; the consumer makes it
take effect once:

- **A consumer's work and its inbox row commit together.** The handler runs as a command of the
  module that owns the consumer (the name's first part, here gamification): one transaction that
  first inserts inbox_record (consumer, event id). A duplicate key means the event was handled,
  and the delivery does nothing. A second delivery arriving while the first runs waits on that row,
  then finds it. Any error rolls back the handler's writes and the inbox row together.
- **An external consumer** (``external=True``: a webhook, a partner call) runs its handler outside
  any transaction, since a call can't be rolled back, and records the inbox row only after the
  handler succeeds. A failure between the two means a second call, so the far end de-duplicates
  on the event id.
- **Failures retry**, ATTEMPTS times in all, each after a random delay up to RETRY_BACKOFF * 2**n
  seconds, at most RETRY_BACKOFF_MAX (building_blocks/tasks.py). After the last, the delivery is
  parked in dead_letter with the whole envelope and the last error, and logged as an alert. So is
  a delivery whose retry the broker refuses: acknowledged as failed, it would be lost. If even the
  dead letter can't be written, a critical log line carries the envelope.
- **A replay** (replay.py, manage.py replay_dead_letters) is a delivery sent with replay=True. Once
  the event is handled, or found handled already, every open letter of that delivery is resolved.
  One that fails again is parked again: its open letter takes the new error.
- **Handlers are plain functions.** An async or generator function is refused: called like a
  function, it would return without running, and the delivery would be recorded as handled.
- **The envelope's correlationid** is the request id while the handler runs, so its log lines and
  the events it publishes carry it. A handler publishing an event passes
  ``causation_id=envelope["id"]`` to outbox.publish.

A handler takes ids and facts from the envelope (ADR-052) and is idempotent on its own key too
(05-events-and-background-work.md): a replay after a dead letter comes under the same event id, but
the same fact can arrive twice under two ids.
"""

import inspect
import logging
import re
import traceback
from contextlib import contextmanager

from celery import shared_task
from celery.exceptions import Retry
from celery.utils.time import get_exponential_backoff_interval
from django.db import IntegrityError, transaction

from building_blocks import clock
from building_blocks.messaging.models import DeadLetter, InboxRecord
from building_blocks.observability.context import request_id
from building_blocks.persistence.command import command
from building_blocks.tasks import QUEUE_TIME_LIMITS, RETRY_BACKOFF, RETRY_BACKOFF_MAX, MuTask

logger = logging.getLogger(__name__)

# Every delivery is tried this many times before it's parked (issue 0062): more than an ordinary
# task's 1 + MAX_RETRIES, since a parked delivery waits for someone to replay it.
ATTEMPTS = 8
TASK_PREFIX = "consumers."
NAME = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
MAX_NAME = 191  # inbox_record.consumer, dead_letter.consumer
# dead_letter.error is TEXT: 65,535 bytes, at most 4 per character.
MAX_ERROR = 16_000

_consumers: dict[str, "ConsumerTask"] = {}


class ConsumerTask(MuTask):
    """One delivery of one event to one consumer. Made with @consumer, never directly."""

    max_retries = ATTEMPTS - 1
    consumer_name: str
    external: bool = False


def consumer_task(name: str) -> ConsumerTask:
    """The task of the consumer called ``name``."""
    return _consumers[name]


def consumer(name: str, queue: str, external: bool = False):
    """Make the decorated ``handler(envelope)`` the consumer ``name``, run on ``queue``."""
    if not isinstance(name, str) or not NAME.fullmatch(name) or len(name) > MAX_NAME:
        raise ValueError(
            f"A consumer is named <module>.<what it does>, such as gamification.apply_karma_change, not {name!r}."
        )
    if queue not in QUEUE_TIME_LIMITS:
        raise ValueError(f"Unknown queue {queue!r}: use one of {', '.join(QUEUE_TIME_LIMITS)}.")
    if name in _consumers:
        raise ValueError(f"There is already a consumer called {name}.")

    def decorate(handler):
        # Called like a function, these return without running their body: the delivery would be
        # recorded as handled and its work never done.
        if inspect.iscoroutinefunction(handler) or inspect.isasyncgenfunction(handler):
            raise TypeError(f"A consumer can't be the async function {handler.__qualname__}.")
        if inspect.isgeneratorfunction(handler):
            raise TypeError(f"A consumer can't be the generator function {handler.__qualname__}.")
        handle = _handled_outside(name, handler) if external else _handled_inside(name, handler)
        soft, hard = QUEUE_TIME_LIMITS[queue]

        def deliver(task, envelope: dict, replay: bool = False) -> str:
            return _deliver(task, name, handle, envelope, replay=replay)

        deliver.__name__ = deliver.__qualname__ = handler.__name__
        deliver.__module__, deliver.__doc__ = handler.__module__, handler.__doc__
        task = shared_task(
            base=ConsumerTask,
            bind=True,
            name=TASK_PREFIX + name,
            queue=queue,
            soft_time_limit=soft,
            time_limit=hard,
            consumer_name=name,
            external=bool(external),
        )(deliver)
        _consumers[name] = task
        return task

    return decorate


def _deliver(task, name: str, handle, envelope: dict, *, replay: bool = False) -> str:
    with _correlated(envelope):
        try:
            outcome = "handled" if handle(envelope) else "duplicate"
            if replay:
                # After the handler's commit: if this fails, the retry finds the event in the inbox
                # and resolves then.
                resolve(name, envelope["id"])
            return outcome
        except Exception as error:
            attempt = task.request.retries + 1
            if attempt >= ATTEMPTS:
                park_or_log(name, envelope, error=describe(error), attempts=attempt)
                return "dead_letter"
            logger.warning(
                "consumer %s failed on event %s (attempt %s of %s): %r",
                name,
                envelope.get("id"),
                attempt,
                ATTEMPTS,
                error,
                extra={"consumer": name, "event_id": envelope.get("id"), "attempt": attempt},
            )
            try:
                raise task.retry(exc=error, countdown=backoff(task.request.retries)) from error
            except Retry:
                raise
            except Exception as unsent:
                # The broker refused the retry. Acknowledged as failed, the delivery would be gone:
                # park it instead, so a replay can still deliver it.
                detail = f"{describe(error)}\nThe retry couldn't be sent: {unsent!r}"
                park_or_log(name, envelope, error=detail, attempts=attempt)
                return "dead_letter"


def park_or_log(name: str, envelope: dict, *, error: str, attempts: int) -> None:
    """park(), or if even that fails, a critical log line carrying the envelope; then re-raise."""
    try:
        park(name, envelope, error=error, attempts=attempts)
    except Exception:
        # Nothing else holds the delivery now: the log line is the only record left of it. The
        # message carries the envelope and the alert, since LOG_FORMAT=text writes only the message.
        logger.critical(
            "dead letter not written (alert dead_letter_lost): consumer %s lost event %s, envelope %s",
            name,
            envelope.get("id"),
            envelope,
            exc_info=True,
            extra={"alert": "dead_letter_lost", "consumer": name, "envelope": envelope},
        )
        raise


def backoff(retries: int) -> int:
    """The delay before retry ``retries`` (0-based): full jitter, as MuTask's autoretry uses."""
    return get_exponential_backoff_interval(
        factor=RETRY_BACKOFF, retries=retries, maximum=RETRY_BACKOFF_MAX, full_jitter=True
    )


def _handled_inside(name: str, handler):
    owner = name.split(".", 1)[0]

    @command(owner)
    def handle(envelope: dict) -> bool:
        if not _first_record(name, envelope["id"]):
            return False
        handler(envelope)
        return True

    return handle


def _handled_outside(name: str, handler):
    def handle(envelope: dict) -> bool:
        event_id = envelope["id"]
        if InboxRecord.objects.filter(consumer=name, event_id=event_id).exists():
            return False
        handler(envelope)
        try:
            InboxRecord.objects.create(consumer=name, event_id=event_id, processed_at=clock.now())
        except IntegrityError:
            pass  # a delivery running at the same time recorded it first
        return True

    return handle


def _first_record(name: str, event_id: str) -> bool:
    """Insert the inbox row in the current transaction: False if this consumer has it already."""
    try:
        with transaction.atomic():  # a savepoint, so a duplicate key leaves the transaction usable
            InboxRecord.objects.create(consumer=name, event_id=event_id, processed_at=clock.now())
    except IntegrityError:
        if InboxRecord.objects.filter(consumer=name, event_id=event_id).exists():
            return False
        raise
    return True


def describe(error: BaseException) -> str:
    """The error as dead_letter.error keeps it: the traceback, its end kept if it's too long."""
    text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    return text if len(text) <= MAX_ERROR else "…" + text[-(MAX_ERROR - 1) :]


def park(name: str, envelope: dict, *, error: str, attempts: int) -> None:
    """Park a delivery in dead_letter. A delivery with an open letter already updates that one.

    A repeated delivery, or a replay that fails again, finds the open letter and gives it its own
    error and attempts, so the letter shows the latest failure; created_at stays the first. The
    check and the insert are two statements, so two deliveries parking at the same moment can each
    add a letter; a replay resolves every open letter of a delivery at once (resolve), so the spare
    costs one alert.
    """
    event_id = envelope["id"]
    error = error[:MAX_ERROR]
    again = DeadLetter.objects.filter(consumer=name, event_id=event_id, resolved_at__isnull=True).update(
        error=error, attempts=attempts
    )
    if not again:
        DeadLetter.objects.create(
            consumer=name,
            event_id=event_id,
            envelope=envelope,
            error=error,
            attempts=attempts,
            created_at=clock.now(),
        )
    # The alert, until metrics exist (issue 0043): 11-reliability-and-observability.md counts dead letters.
    logger.error(
        "dead letter: %s parked event %s (%s) after %s attempts%s",
        name,
        event_id,
        envelope.get("type"),
        attempts,
        " again" if again else "",
        extra={"alert": "dead_letter", "consumer": name, "event_id": event_id, "attempts": attempts},
    )


def resolve(name: str, event_id: str) -> int:
    """Resolve every open dead letter of a delivery its consumer has now handled; return how many."""
    resolved = DeadLetter.objects.filter(consumer=name, event_id=event_id, resolved_at__isnull=True).update(
        resolved_at=clock.now()
    )
    if resolved:
        logger.info(
            "dead letter resolved: %s handled event %s on replay",
            name,
            event_id,
            extra={"consumer": name, "event_id": event_id, "resolved": resolved},
        )
    return resolved


@contextmanager
def _correlated(envelope: dict):
    token = request_id.set(envelope.get("correlationid"))
    try:
        yield
    finally:
        request_id.reset(token)
