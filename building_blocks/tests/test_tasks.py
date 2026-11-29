"""building_blocks.tasks (issue 0065): MuTask defaults, the retry policy and the ETA guard.

Tasks run eagerly (Task.apply) or not at all: nothing here needs a worker, a broker or Redis.
"""

from datetime import datetime, timedelta, timezone

import pytest
from celery import current_app
from celery.utils import time as celery_time

from building_blocks import clock, tasks
from building_blocks.errors import DependencyUnavailable
from building_blocks.tasks import EtaTooFar, MuTask, mu_task

calls = {"flaky": 0, "broken": 0, "once": 0}


@mu_task("default", idempotent=True, autoretry_for=(DependencyUnavailable,))
def flaky(fail_times):
    calls["flaky"] += 1
    if calls["flaky"] <= fail_times:
        raise DependencyUnavailable()
    return "done"


@mu_task("default", idempotent=True, autoretry_for=(DependencyUnavailable,))
def broken():
    calls["broken"] += 1
    raise KeyError("not declared, so never retried")


@mu_task("critical", idempotent=False)
def send_once():
    calls["once"] += 1
    raise DependencyUnavailable()


@mu_task("default", idempotent=True)
def quick():
    return "quick"


@mu_task("bulk", idempotent=True)
def bulk_job():
    return "bulk"


@mu_task("default", idempotent=True, soft_time_limit=10, time_limit=20, max_retries=2)
def tuned():
    return "tuned"


@pytest.fixture(autouse=True)
def reset_calls():
    for key in calls:
        calls[key] = 0


def instance(task):
    """The registered task instance behind a shared_task proxy."""
    return current_app.tasks[task.name]


# Defaults


def test_mu_task_builds_a_mu_task():
    assert isinstance(flaky, MuTask)


def test_idempotent_tasks_ack_late_and_reject_on_worker_lost():
    assert flaky.acks_late is True
    assert flaky.reject_on_worker_lost is True
    assert MuTask.acks_late is True
    assert MuTask.reject_on_worker_lost is True


@pytest.mark.parametrize(
    ("task", "queue", "soft", "hard"),
    [(send_once, "critical", 30, 60), (flaky, "default", 240, 300), (bulk_job, "bulk", 1500, 1800)],
)
def test_each_queue_sets_its_time_limits(task, queue, soft, hard):
    assert task.queue == queue
    assert (task.soft_time_limit, task.time_limit) == (soft, hard)


def test_every_queue_has_time_limits_with_the_soft_one_first():
    for queue, (soft, hard) in tasks.QUEUE_TIME_LIMITS.items():
        assert 0 < soft < hard, queue


def test_a_task_can_shorten_its_limits_and_retries():
    assert (tuned.soft_time_limit, tuned.time_limit, tuned.max_retries) == (10, 20, 2)


def test_the_message_goes_to_the_declared_queue(monkeypatch):
    sent = {}
    monkeypatch.setattr(current_app, "send_task", lambda name, *args, **kwargs: sent.update(kwargs, name=name))

    bulk_job.apply_async()

    assert sent["name"] == bulk_job.name
    assert sent["queue"] == "bulk"


def test_the_route_is_the_declared_queue():
    assert current_app.amqp.router.route({"queue": bulk_job.queue}, bulk_job.name)["queue"].name == "bulk"
    assert bulk_job._get_exec_options()["queue"] == "bulk"


@pytest.mark.parametrize(
    "opts",
    [
        {"soft_time_limit": 60, "time_limit": 60},
        {"soft_time_limit": 0},
        {"time_limit": None},
        {"max_retries": None},
        {"max_retries": 6},
        {"max_retries": -1},
        {"max_retries": True},
    ],
)
def test_limits_and_retries_stay_bounded(opts):
    with pytest.raises(ValueError):
        mu_task("default", idempotent=True, **opts)


@pytest.mark.parametrize(
    "key",
    [
        "acks_late",
        "reject_on_worker_lost",
        "retry_backoff",
        "retry_backoff_max",
        "retry_jitter",
        "retry_kwargs",
        "base",
        "queue",
    ],
)
def test_the_retry_and_ack_policy_cant_be_overridden(key):
    with pytest.raises(TypeError, match=key):
        mu_task("default", idempotent=True, **{key: False})


def test_an_unknown_queue_is_refused():
    with pytest.raises(ValueError, match="nowhere"):
        mu_task("nowhere", idempotent=True)


def test_idempotency_must_be_declared():
    with pytest.raises(TypeError):
        mu_task("default")


# Retry policy


def test_a_declared_exception_is_retried_then_succeeds():
    result = flaky.apply(args=(2,))

    assert result.get() == "done"
    assert calls["flaky"] == 3


def test_retries_stop_after_five():
    result = flaky.apply(args=(100,))

    assert result.failed()
    assert isinstance(result.result, DependencyUnavailable)
    assert calls["flaky"] == 1 + tasks.MAX_RETRIES == 6


def test_an_undeclared_exception_is_not_retried():
    result = broken.apply()

    assert result.failed()
    assert isinstance(result.result, KeyError)
    assert calls["broken"] == 1


def _record_countdowns(monkeypatch, task):
    countdowns = []
    registered = instance(task)
    original = registered.retry

    def retry(*args, **kwargs):
        countdowns.append(kwargs.get("countdown"))
        return original(*args, **kwargs)

    monkeypatch.setattr(registered, "retry", retry)
    return countdowns


def test_backoff_is_exponential_up_to_its_cap(monkeypatch):
    # With the jitter pinned to its top value, the delays are the exponential series.
    monkeypatch.setattr(celery_time.random, "randrange", lambda n: n - 1)
    countdowns = _record_countdowns(monkeypatch, flaky)

    flaky.apply(args=(100,))

    assert countdowns[:5] == [2, 4, 8, 16, 32]
    assert flaky.retry_backoff_max == tasks.RETRY_BACKOFF_MAX
    assert tasks.RETRY_BACKOFF_MAX * 2 < tasks.DEFAULT_VISIBILITY_TIMEOUT


def test_backoff_is_jittered(monkeypatch):
    monkeypatch.setattr(celery_time.random, "randrange", lambda n: 0)
    countdowns = _record_countdowns(monkeypatch, flaky)

    flaky.apply(args=(100,))

    assert flaky.retry_jitter is True
    assert countdowns[:5] == [0, 0, 0, 0, 0]


def test_a_task_that_isnt_idempotent_is_never_retried_or_redelivered():
    assert send_once.acks_late is False
    assert send_once.reject_on_worker_lost is False
    assert send_once.max_retries == 0

    result = send_once.apply()

    assert result.failed()
    assert calls["once"] == 1


def test_a_task_that_isnt_idempotent_cant_declare_retries():
    with pytest.raises(ValueError, match="idempotent"):
        mu_task("default", idempotent=False, autoretry_for=(DependencyUnavailable,))


def test_a_retry_cant_raise_the_retry_cap():
    task = instance(flaky)

    with pytest.raises(ValueError, match="at most 5"):
        task.retry(max_retries=50)


def test_a_task_that_isnt_idempotent_cant_retry_by_hand():
    with pytest.raises(RuntimeError, match="idempotent"):
        instance(send_once).retry(exc=DependencyUnavailable())


# The ETA guard


@pytest.fixture
def eager(monkeypatch):
    """apply_async runs the task in-process instead of sending it, so nothing needs a broker."""
    monkeypatch.setattr(current_app.conf, "task_always_eager", True)


# settings.py sets CELERY_BROKER_TRANSPORT_OPTIONS, and Celery reads the prefixed key first.
TRANSPORT_OPTIONS = "CELERY_BROKER_TRANSPORT_OPTIONS"


@pytest.fixture
def visibility(monkeypatch):
    def set_timeout(seconds):
        monkeypatch.setitem(current_app.conf, TRANSPORT_OPTIONS, {"visibility_timeout": seconds})

    return set_timeout


def test_a_ten_hour_countdown_raises_instead_of_queueing(monkeypatch):
    sent = []
    monkeypatch.setattr(current_app, "send_task", lambda *args, **kwargs: sent.append(args))

    with pytest.raises(EtaTooFar, match="36000"):
        bulk_job.apply_async(countdown=10 * 60 * 60)
    with pytest.raises(EtaTooFar):
        bulk_job.s().apply_async(countdown=10 * 60 * 60)

    assert sent == []


def test_a_far_eta_raises():
    with pytest.raises(EtaTooFar):
        bulk_job.apply_async(eta=clock.now() + timedelta(hours=10))


def test_a_far_eta_given_as_text_raises():
    with pytest.raises(EtaTooFar):
        bulk_job.apply_async(eta=(clock.now() + timedelta(hours=10)).isoformat())


def test_an_eta_text_ending_in_z_is_read_as_utc(eager):
    soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    far = (datetime.now(timezone.utc) + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    assert bulk_job.apply_async(eta=soon).get() == "bulk"
    with pytest.raises(EtaTooFar):
        bulk_job.apply_async(eta=far)


def test_a_naive_eta_is_refused():
    with pytest.raises(ValueError, match="naive"):
        bulk_job.apply_async(eta=datetime.utcnow() + timedelta(seconds=10))  # noqa: DTZ003


def test_a_short_delay_is_sent(eager):
    assert bulk_job.apply_async(countdown=60).get() == "bulk"
    assert bulk_job.apply_async(eta=clock.now() + timedelta(minutes=5)).get() == "bulk"
    assert bulk_job.apply_async().get() == "bulk"
    assert bulk_job.delay().get() == "bulk"


def test_the_limit_is_half_the_configured_visibility_timeout(eager, visibility):
    # A short task (default queue, 300 s hard limit): half the timeout is the tighter bound.
    visibility(1200)

    assert quick.apply_async(countdown=600).get() == "quick"
    with pytest.raises(EtaTooFar, match="1200"):
        quick.apply_async(countdown=601)
    with pytest.raises(EtaTooFar):
        quick.apply_async(eta=datetime.now(timezone.utc) + timedelta(seconds=700))

    visibility(48 * 60 * 60)

    assert quick.apply_async(countdown=10 * 60 * 60).get() == "quick"


def test_the_delay_plus_the_run_time_must_fit_in_the_visibility_timeout(eager, visibility):
    # Redis counts from delivery: an eta message waits unacknowledged, then (acks_late) stays so
    # while it runs. A bulk task may run 1800 s, so at 3600 s it may wait at most 3600 - 1800 - 60.
    visibility(3600)

    assert bulk_job.apply_async(countdown=1740).get() == "bulk"
    with pytest.raises(EtaTooFar, match="1800"):
        bulk_job.apply_async(countdown=1741)


def test_a_task_that_cant_finish_within_the_timeout_is_refused_even_without_a_delay(eager, visibility):
    visibility(1000)

    with pytest.raises(EtaTooFar):
        bulk_job.apply_async()


def test_the_redis_default_applies_when_none_is_configured(eager, monkeypatch):
    monkeypatch.setitem(current_app.conf, TRANSPORT_OPTIONS, {})

    assert tasks.visibility_timeout(current_app) == tasks.DEFAULT_VISIBILITY_TIMEOUT == 3600
    with pytest.raises(EtaTooFar):
        bulk_job.apply_async(countdown=1801)


def test_the_app_reads_the_visibility_timeout_from_settings():
    from django.conf import settings

    configured = settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"]

    assert configured == current_app.conf.broker_transport_options["visibility_timeout"]
    assert tasks.visibility_timeout(current_app) == configured


def test_every_queue_finishes_within_the_visibility_timeout():
    longest = max(hard for _, hard in tasks.QUEUE_TIME_LIMITS.values())

    assert longest < tasks.visibility_timeout(current_app)
    assert longest < tasks.MIN_VISIBILITY_TIMEOUT
