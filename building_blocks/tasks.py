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

Workers running MuTasks should use worker_prefetch_multiplier=1 (Celery's advice with acks_late):
prefetched messages are delivered, so they count against the visibility timeout while they wait
behind a long task. The worker groups set this (issue 0064's deployment work).
"""

from celery import Task, shared_task
from dateutil.parser import isoparse

from building_blocks import clock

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
