"""The Celery task base: time limits, safe acknowledgement, bounded retries (issue 0065, ADR-042).

Every task may run twice (docs/architecture/05-events-and-background-work.md), so every new task
is a MuTask, made with mu_task, and says whether it is idempotent:

    from building_blocks.errors import DependencyUnavailable
    from building_blocks.tasks import mu_task

    @mu_task("notifications", idempotent=True, autoretry_for=(DependencyUnavailable,))
    def deliver(notification_id: str) -> None:
        ...

What a MuTask gets:
- Its queue, as its route. The queue must be one of QUEUE_TIME_LIMITS, which match the queues in
  mulearnbackend/celery_routing.py (tests/architecture/test_task_routing.py checks both).
- The queue's soft and hard time limits. A task can pass shorter ones; it can't remove them.
- If idempotent: acks_late and reject_on_worker_lost, so a crashed worker's task runs again, and
  retries for the exceptions it lists in autoretry_for: at most MAX_RETRIES, each after a random
  delay between 0 and RETRY_BACKOFF * 2**n seconds (full jitter), at most RETRY_BACKOFF_MAX. Any
  other exception fails the task at once.
- If not idempotent: the message is acknowledged before the task runs and the task never retries
  (it can't list autoretry_for or call self.retry), so it runs at most once.
- apply_async (and so delay, signatures, groups and retry countdowns) raises EtaTooFar for an eta
  or countdown that the broker can't hold safely: more than half the visibility timeout away, or
  so far away that the delay plus the task's hard time limit plus RUN_MARGIN passes the timeout.
  Redis counts the timeout from delivery, so such a message would be delivered again and a second
  copy would run. Store a due row and let a scheduled task pick it up instead. Later links of a
  chain are checked when the worker sends them; app.send_task bypasses the guard (don't use it).
- A retry can lower max_retries but never raise it above MAX_RETRIES.

The visibility timeout is CELERY_VISIBILITY_TIMEOUT (mulearnbackend/config_settings.py), which
settings.py passes to the broker. The guard reads it from the Celery app's configuration.

Legacy tasks are sent with safe_enqueue(task, *args, **kwargs), never .delay() (issue 0069,
ADR-041): it sends once the transaction commits, and keeps the task in the outbox if the broker is
down, so a committed request never turns into an error. A task whose arguments must never be
written down, such as an access token, is sent with send_on_commit instead (issue 0070): the same
timing, but a refused send raises, as .delay() did, and nothing is stored.

Workers running MuTasks should use worker_prefetch_multiplier=1 (Celery's advice with acks_late):
prefetched messages are delivered, so they count against the visibility timeout while they wait
behind a long task. The worker groups set this (issue 0064's deployment work).
"""

import json
import logging
import math

from celery import Task, shared_task
from dateutil.parser import isoparse
from django.db import transaction

from building_blocks import clock, request_deadline

logger = logging.getLogger(__name__)

# Soft and hard time limits in seconds, per queue. The soft limit raises SoftTimeLimitExceeded in
# the task so it can clean up; the hard limit kills the worker process.
QUEUE_TIME_LIMITS = {
    "critical": (30, 60),
    "default": (240, 300),
    "projections": (240, 300),
    "notifications": (240, 300),
    "integrations": (240, 300),
    "bulk": (1500, 1800),
}
DEFAULT_QUEUE = "default"

MAX_RETRIES = 5
# The delay before retry n (0-based) is random between 0 and RETRY_BACKOFF * 2**n, at most
# RETRY_BACKOFF_MAX. Celery computes it (celery.utils.time.get_exponential_backoff_interval).
RETRY_BACKOFF = 2
RETRY_BACKOFF_MAX = 600

# Kombu's Redis transport uses one hour when no visibility_timeout is configured.
DEFAULT_VISIBILITY_TIMEOUT = 3600
# Redis counts the visibility timeout from delivery. An eta message is delivered at once and waits
# unacknowledged until its eta; an acks_late task then stays unacknowledged while it runs. So the
# delay plus the task's hard time limit, plus this margin (kombu checks every 10 s), must fit inside
# the timeout, or Redis delivers the message again and a second copy runs alongside the first.
RUN_MARGIN = 60
# The longest task must at least fit with no delay at all.
MIN_VISIBILITY_TIMEOUT = max(hard for _, hard in QUEUE_TIME_LIMITS.values()) + RUN_MARGIN

# Set by mu_task from the queue and idempotency; a task can't pass them.
_FIXED_OPTIONS = (
    "base",
    "queue",
    "acks_late",
    "reject_on_worker_lost",
    "retry_backoff",
    "retry_backoff_max",
    "retry_jitter",
    "retry_kwargs",
)


class EtaTooFar(ValueError):
    """An eta or countdown further away than the broker can hold a message safely."""


def visibility_timeout(app) -> int:
    """The broker's visibility timeout in seconds, as the Celery app is configured."""
    options = app.conf.broker_transport_options or {}
    return int(options.get("visibility_timeout", DEFAULT_VISIBILITY_TIMEOUT))


def _delay_seconds(countdown, eta) -> float:
    """How far away the latest of ``countdown`` and ``eta`` is, in seconds (0 for neither)."""
    delays = [0.0]
    if countdown is not None:
        delays.append(float(countdown))
    if eta is not None:
        if isinstance(eta, str):
            # isoparse also reads a trailing "Z", which fromisoformat refuses on Python 3.10.
            eta = isoparse(eta)
        if eta.tzinfo is None or eta.utcoffset() is None:
            raise ValueError(f"eta {eta!r} is naive: pass an aware datetime, such as clock.now() + timedelta(...).")
        delays.append((eta - clock.now()).total_seconds())
    return max(delays)


class MuTask(Task):
    """The base of every new task. Make tasks with mu_task, which sets the queue and limits."""

    acks_late = True
    reject_on_worker_lost = True
    idempotent = True
    soft_time_limit, time_limit = QUEUE_TIME_LIMITS[DEFAULT_QUEUE]
    autoretry_for = ()
    max_retries = MAX_RETRIES
    retry_backoff = RETRY_BACKOFF
    retry_backoff_max = RETRY_BACKOFF_MAX
    retry_jitter = True

    def apply_async(
        self, args=None, kwargs=None, task_id=None, producer=None, link=None, link_error=None, shadow=None, **options
    ):
        delay = _delay_seconds(options.get("countdown"), options.get("eta"))
        timeout = visibility_timeout(self._get_app())
        # ADR-042: at most half the timeout; and the delay plus the run time must fit inside it.
        allowed = min(timeout / 2, timeout - self.time_limit - RUN_MARGIN)
        if delay > allowed:
            raise EtaTooFar(
                f"{self.name} would start {delay:.0f} s from now and may run for {self.time_limit} s, but the "
                f"broker's visibility timeout is {timeout} s, so it may wait at most {max(allowed, 0):.0f} s. "
                "Otherwise Redis delivers it again and a second copy runs. Store a due row and let a "
                "scheduled task pick it up instead."
            )
        return super().apply_async(args, kwargs, task_id, producer, link, link_error, shadow, **options)

    def retry(self, *args, **kwargs):
        if not self.idempotent:
            raise RuntimeError(f"{self.name} isn't idempotent, so it can't retry: a retry could repeat its effect.")
        cap = kwargs.get("max_retries")
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap > MAX_RETRIES):
            raise ValueError(f"{self.name}: retries are capped at {MAX_RETRIES}, so max_retries must be at most 5.")
        return super().retry(*args, **kwargs)


def _check_limits(soft, hard) -> None:
    for name, limit in (("soft_time_limit", soft), ("time_limit", hard)):
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
            raise ValueError(f"{name} must be a positive number of seconds, not {limit!r}.")
    if soft >= hard:
        raise ValueError(f"soft_time_limit ({soft}) must be less than time_limit ({hard}).")


def mu_task(queue: str, *, idempotent: bool, **opts):
    """A decorator that makes the function a MuTask on ``queue``. Other options go to shared_task.

    ``idempotent`` must be given: True when running the task twice has the same effect as once.
    Pass ``autoretry_for`` (a tuple of exception types) to retry on them; only idempotent tasks may.
    ``soft_time_limit``, ``time_limit`` and ``max_retries`` may be lowered from the defaults.
    """
    if queue not in QUEUE_TIME_LIMITS:
        raise ValueError(f"Unknown queue {queue!r}: use one of {', '.join(QUEUE_TIME_LIMITS)}.")
    for key in _FIXED_OPTIONS:
        if key in opts:
            raise TypeError(f"mu_task sets {key} itself; it can't be passed.")

    default_soft, default_hard = QUEUE_TIME_LIMITS[queue]
    soft = opts.pop("soft_time_limit", default_soft)
    hard = opts.pop("time_limit", default_hard)
    _check_limits(soft, hard)

    max_retries = opts.pop("max_retries", MAX_RETRIES)
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= MAX_RETRIES:
        raise ValueError(f"max_retries must be a whole number from 0 to {MAX_RETRIES}, not {max_retries!r}.")

    autoretry_for = tuple(opts.pop("autoretry_for", ()))
    if not idempotent:
        if autoretry_for:
            raise ValueError("A task that isn't idempotent can't retry: pass idempotent=True or drop autoretry_for.")
        max_retries = 0

    return shared_task(
        base=MuTask,
        queue=queue,
        idempotent=bool(idempotent),
        acks_late=bool(idempotent),
        reject_on_worker_lost=bool(idempotent),
        soft_time_limit=soft,
        time_limit=hard,
        max_retries=max_retries,
        autoretry_for=autoretry_for,
        **opts,
    )


def safe_enqueue(task, *args, **kwargs) -> None:
    """Send a task once the current transaction commits, or at once outside one (issue 0069).

    - **Commit, then send.** A task sent inside a transaction could run before the data it reads
      commits, or for a change that rolls back. A rollback sends nothing.
    - **The broker refused it,** or didn't answer: the send goes over a bounded connection
      (messaging/relay.py, send_bounded), so a hung broker fails it within about 8.5 s instead of
      holding the request. The task then goes in the outbox (messaging/enqueue.py) and is sent
      later, so the request still succeeds. If the outbox insert fails too, this raises: after a
      commit, from the block that committed, and Django then skips that transaction's later
      on_commit callbacks.
    - **Plain JSON arguments only:** str, int, float, bool, None, and lists and dicts of them with
      string keys. The outbox keeps them as JSON, so a UUID or datetime that the broker would carry
      would reach the task as a string. Anything else raises TypeError here, at the call. The
      arguments are copied at the call, so changing them before the commit changes nothing.
    """
    args, kwargs = _plain_copy("safe_enqueue", task, args, kwargs)
    _after_commit(lambda: _send_or_store(task, args, kwargs))


def send_on_commit(task, *args, **kwargs) -> None:
    """Send a task once the current transaction commits, or at once outside one, and never store
    its arguments (issue 0070). For arguments that must not be written down, such as an access token.

    As safe_enqueue: a rollback sends nothing, the send is bounded (a hung broker fails it within
    about 8.5 s), and the arguments must be plain JSON and are copied at the call. Unlike it, a
    refused send isn't kept in the outbox: this raises the broker's error, as .delay() did, and the
    task is lost. After a commit it raises from the block that committed, and Django then skips that
    transaction's later on_commit callbacks.
    """
    args, kwargs = _plain_copy("send_on_commit", task, args, kwargs)
    _after_commit(lambda: _send(task, args, kwargs))


def _plain_copy(caller: str, task, args: tuple, kwargs: dict) -> tuple[list, dict]:
    """A copy of the arguments; TypeError, naming the caller and the task, if they aren't plain JSON."""
    for where, value in (("args", args), ("kwargs", kwargs)):
        problem = _not_plain_json(value, where)
        if problem is not None:
            raise TypeError(
                f"{caller}({task.name}): {problem}, which isn't plain JSON. Pass str(...) for an id, "
                ".isoformat() for a time."
            )
    copied_args, copied_kwargs = json.loads(json.dumps([list(args), kwargs]))
    return copied_args, copied_kwargs


def _after_commit(send) -> None:
    """Call send once the current transaction commits, or now outside one.

    A task sent is a change (issue 0033, building_blocks/request_deadline.py): from then on the
    request runs to the end, and a GET whose time is already up is stopped before it sends one, so a
    client's retry can't send it twice. It counts when the send is arranged, inside the transaction:
    a stop there rolls the transaction back. Raised from Django's on_commit loop instead, it would
    come after the COMMIT and skip the transaction's other callbacks.
    """
    request_deadline.changed_something()
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(send)
    else:
        send()


def _not_plain_json(value, where: str) -> str | None:
    """What isn't plain JSON in value (where names it), or None."""
    if value is None or isinstance(value, (str, bool, int)):
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else f"{where} is {value!r}"
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            problem = _not_plain_json(item, f"{where}[{index}]")
            if problem is not None:
                return problem
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                return f"{where} has the key {key!r}"
            problem = _not_plain_json(item, f"{where}[{key!r}]")
            if problem is not None:
                return problem
        return None
    return f"{where} is a {type(value).__name__}"


def _send(task, args: list, kwargs: dict) -> None:
    # Imported here: settings import this module before the apps, and so the outbox's models, load.
    from building_blocks.messaging import relay

    relay.send_bounded(task, args=args, kwargs=kwargs)


def _send_or_store(task, args: list, kwargs: dict) -> None:
    from building_blocks.messaging import enqueue

    try:
        _send(task, args, kwargs)
        return
    except Exception as error:
        refused = error

    try:
        event_id = enqueue.store(task.name, args, kwargs)
    except Exception:
        logger.critical(
            "task %s lost: the broker refused it (%r) and the outbox insert failed",
            task.name,
            refused,
            exc_info=True,
            extra={"alert": "task_lost", "task": task.name},
        )
        raise
    logger.warning(
        "the broker refused task %s (%r): it is in the outbox as event %s and is sent later",
        task.name,
        refused,
        event_id,
        extra={"task": task.name, "event_id": event_id},
    )
