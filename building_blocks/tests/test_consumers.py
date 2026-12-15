"""The consumer registry, the @consumer decorator and dispatch's fan-out, without a database (issue 0062).

What a delivery does in the database (the inbox, retries, dead letters) is in
building_blocks/tests/mysql/test_consumers.py. Each test here gets an empty registry.
"""

from dataclasses import dataclass

import pytest
from celery import current_app
from celery.exceptions import Reject
from celery.utils import time as celery_time
from kombu.exceptions import OperationalError as BrokerError

from building_blocks import tasks
from building_blocks.messaging import consumer as consumer_module
from building_blocks.messaging import dispatch as dispatch_module
from building_blocks.messaging import registry
from building_blocks.messaging.consumer import ATTEMPTS, ConsumerTask, consumer
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.messaging.registry import consumers_for, subscribe, subscriptions
from building_blocks.tasks import MuTask


@dataclass(frozen=True)
class Noticed(IntegrationEvent):
    EVENT_TYPE = "registry_probe.noticed"
    VERSION = 3
    PRODUCER = "registry_probe"


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch):
    monkeypatch.setattr(registry, "_subscriptions", {})
    monkeypatch.setattr(consumer_module, "_consumers", {})
    yield
    # Celery keeps a task by name, and would hand the next test this one's.
    for name in [name for name in current_app.tasks if name.startswith("consumers.registry_probe.")]:
        current_app.tasks.pop(name)


def handler(envelope):
    return None


def a_consumer(name="registry_probe.notice", queue="default", **options):
    return consumer(name, queue=queue, **options)(handler)


# ── @consumer ───────────────────────────────────────────────────────────────


def test_a_consumer_is_a_mu_task_on_its_queue_named_after_it():
    task = a_consumer(queue="projections")

    assert isinstance(task, ConsumerTask) and isinstance(task, MuTask)
    assert (task.name, task.queue, task.consumer_name) == (
        "consumers.registry_probe.notice",
        "projections",
        "registry_probe.notice",
    )
    assert (task.soft_time_limit, task.time_limit) == tasks.QUEUE_TIME_LIMITS["projections"]
    assert (task.acks_late, task.reject_on_worker_lost, task.idempotent) == (True, True, True)
    assert task.external is False


def test_a_consumer_tries_a_delivery_eight_times():
    task = a_consumer()

    assert ATTEMPTS == 8
    assert task.max_retries == ATTEMPTS - 1


def test_an_external_consumer_says_so():
    assert a_consumer(external=True).external is True


async def async_handler(envelope):
    return None


async def async_generator_handler(envelope):
    yield


def generator_handler(envelope):
    yield


@pytest.mark.parametrize(
    "handler, kind",
    [(async_handler, "async"), (async_generator_handler, "async"), (generator_handler, "generator")],
)
def test_a_consumer_is_a_plain_function_since_any_other_would_return_without_running(handler, kind):
    with pytest.raises(TypeError, match=f"can't be the {kind} function"):
        consumer("registry_probe.notice", queue="default")(handler)

    assert "registry_probe.notice" not in consumer_module._consumers


@pytest.mark.parametrize(
    "name",
    ["notice", "Registry.notice", "registry_probe.notice.again", "registry-probe.notice", "", None, "a." + "b" * 190],
)
def test_a_consumer_is_named_module_dot_what_it_does(name):
    with pytest.raises(ValueError, match="<module>.<what it does>"):
        a_consumer(name=name)


def test_a_consumer_runs_on_a_declared_queue():
    with pytest.raises(ValueError, match="Unknown queue"):
        a_consumer(queue="fast")


def test_two_consumers_cant_share_a_name():
    a_consumer()

    with pytest.raises(ValueError, match="already a consumer"):
        a_consumer()


def test_the_delay_before_each_retry_is_jittered_and_capped(monkeypatch):
    monkeypatch.setattr(celery_time.random, "randrange", lambda n: n - 1)
    top = [consumer_module.backoff(retries) for retries in range(ATTEMPTS - 1)]
    monkeypatch.setattr(celery_time.random, "randrange", lambda n: 0)
    bottom = [consumer_module.backoff(retries) for retries in range(ATTEMPTS - 1)]

    assert top == [2, 4, 8, 16, 32, 64, 128]
    assert bottom == [0] * (ATTEMPTS - 1)
    assert consumer_module.backoff(30) <= tasks.RETRY_BACKOFF_MAX


def test_an_overlong_error_keeps_its_end():
    try:
        raise RuntimeError("x" * 30_000 + " the end")
    except RuntimeError as error:
        kept = consumer_module.describe(error)

    assert len(kept) == consumer_module.MAX_ERROR
    assert kept.startswith("…")
    assert kept.endswith(" the end\n")


# ── @subscribe ──────────────────────────────────────────────────────────────


def test_a_subscriber_takes_the_events_current_version_by_default():
    subscribe(Noticed)(a_consumer())

    assert consumers_for("registry_probe.noticed", 3) == ["registry_probe.notice"]
    assert consumers_for("registry_probe.noticed", 2) == []
    assert consumers_for("registry_probe.other", 3) == []


def test_a_subscriber_may_take_several_versions():
    subscribe(Noticed, accepts={2, 3})(a_consumer())

    assert [consumers_for("registry_probe.noticed", v) for v in (1, 2, 3)] == [
        [],
        ["registry_probe.notice"],
        ["registry_probe.notice"],
    ]


def test_subscriptions_list_every_subscriber_whatever_it_takes():
    subscribe(Noticed)(a_consumer(name="registry_probe.b_reader"))
    subscribe(Noticed, accepts={1})(a_consumer(name="registry_probe.a_reader"))

    assert [(s.consumer, sorted(s.accepts)) for s in subscriptions("registry_probe.noticed")] == [
        ("registry_probe.a_reader", [1]),
        ("registry_probe.b_reader", [3]),
    ]


def test_subscribe_goes_above_consumer():
    with pytest.raises(TypeError, match="above @consumer"):
        subscribe(Noticed)(handler)


@pytest.mark.parametrize("accepts", [set(), {0}, {True}, {"1"}, {1.0}])
def test_a_subscriber_takes_whole_versions_from_1(accepts):
    with pytest.raises(ValueError, match="versions from 1"):
        subscribe(Noticed, accepts=accepts)


def test_subscribing_again_must_take_the_same_versions():
    task = a_consumer()
    subscribe(Noticed)(task)
    subscribe(Noticed)(task)  # importing twice is harmless

    with pytest.raises(ValueError, match="already takes"):
        subscribe(Noticed, accepts={2})(task)


# ── dispatch ────────────────────────────────────────────────────────────────


class Sent:
    def __init__(self, monkeypatch):
        self.sent, self.parked = [], []
        monkeypatch.setattr(
            ConsumerTask, "apply_async", lambda task, args=None, **options: self.sent.append((task.name, args))
        )

        def record(name, envelope, **details):
            self.parked.append((name, details))

        monkeypatch.setattr(dispatch_module, "park", record)
        monkeypatch.setattr(dispatch_module, "park_or_log", record)


def sends_failing(monkeypatch, *, failures):
    """Replace the sends to consumers; failures(consumer, try number) says whether a send fails."""
    tries = []

    def send(task, args=None, **options):
        tries.append(task.consumer_name)
        if failures(task.consumer_name, tries.count(task.consumer_name)):
            raise BrokerError(f"the broker is down for {task.consumer_name}")

    monkeypatch.setattr(ConsumerTask, "apply_async", send)
    return tries


def test_dispatch_sends_an_event_to_each_consumer_that_takes_its_version(monkeypatch):
    sent = Sent(monkeypatch)
    subscribe(Noticed)(a_consumer(name="registry_probe.one"))
    subscribe(Noticed, accepts={3, 4})(a_consumer(name="registry_probe.two"))
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    dispatch_module.dispatch.run(envelope)

    assert sent.sent == [("consumers.registry_probe.one", [envelope]), ("consumers.registry_probe.two", [envelope])]
    assert sent.parked == []


def test_dispatch_parks_an_event_for_a_subscriber_that_doesnt_take_its_version(monkeypatch):
    sent = Sent(monkeypatch)
    subscribe(Noticed, accepts={1, 2})(a_consumer(name="registry_probe.old"))
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    dispatch_module.dispatch.run(envelope)

    assert sent.sent == []
    assert sent.parked == [
        (
            "registry_probe.old",
            {"error": "registry_probe.old takes registry_probe.noticed v1, v2, not v3.", "attempts": 0},
        )
    ]


def test_dispatch_refuses_an_envelope_without_a_canonical_id(monkeypatch):
    Sent(monkeypatch)
    envelope = {**Noticed(aggregate_type="probe", aggregate_id="1").to_envelope(), "id": "NOT-A-UUID"}

    with pytest.raises(ValueError, match="UUID"):
        dispatch_module.dispatch.run(envelope)


def test_a_failed_send_is_retried_to_that_consumer_only(monkeypatch):
    sent = Sent(monkeypatch)
    tries = sends_failing(
        monkeypatch, failures=lambda consumer, attempt: consumer == "registry_probe.two" and attempt == 1
    )
    for name in ("registry_probe.one", "registry_probe.two", "registry_probe.three"):
        subscribe(Noticed)(a_consumer(name=name))
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    result = dispatch_module.dispatch.apply(args=[envelope])

    assert result.successful()
    # One failing send doesn't stop the others, and the retry goes to it alone.
    assert tries == ["registry_probe.one", "registry_probe.three", "registry_probe.two", "registry_probe.two"]
    assert sent.parked == []


def test_a_consumer_dispatch_still_cant_reach_after_its_last_attempt_gets_a_dead_letter(monkeypatch):
    sent = Sent(monkeypatch)
    tries = sends_failing(monkeypatch, failures=lambda consumer, attempt: consumer == "registry_probe.down")
    subscribe(Noticed)(a_consumer(name="registry_probe.down"))
    subscribe(Noticed)(a_consumer(name="registry_probe.up"))
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    result = dispatch_module.dispatch.apply(args=[envelope])

    assert result.successful()
    assert tries == ["registry_probe.down", "registry_probe.up"] + ["registry_probe.down"] * tasks.MAX_RETRIES
    [(name, details)] = sent.parked
    assert (name, details["attempts"]) == ("registry_probe.down", 0)
    assert details["error"].startswith(
        f"Dispatch couldn't send the event to registry_probe.down: it failed {tasks.MAX_RETRIES + 1} times.\n"
    )
    assert "OperationalError: the broker is down for registry_probe.down" in details["error"]


def test_a_consumer_dispatch_cant_reach_gets_a_dead_letter_when_the_broker_refuses_the_retry(monkeypatch):
    sent = Sent(monkeypatch)
    tries = sends_failing(monkeypatch, failures=lambda consumer, attempt: True)
    subscribe(Noticed)(a_consumer())
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    def refused(*args, **kwargs):
        # What Task.retry raises when the broker won't take the retry.
        raise Reject(BrokerError("the broker refused the retry"), requeue=False)

    monkeypatch.setattr(current_app.tasks[dispatch_module.TASK_NAME], "retry", refused)

    result = dispatch_module.dispatch.apply(args=[envelope])

    assert result.successful()
    assert tries == ["registry_probe.notice"]
    [(name, details)] = sent.parked
    assert (name, details["attempts"]) == ("registry_probe.notice", 0)
    assert details["error"].startswith("Dispatch couldn't send the event to registry_probe.notice: the broker refused")


def test_a_retry_naming_a_consumer_this_worker_doesnt_have_counts_it_unsent_so_it_is_parked_at_the_end(monkeypatch):
    sent = Sent(monkeypatch)
    tries = sends_failing(monkeypatch, failures=lambda consumer, attempt: False)
    subscribe(Noticed)(a_consumer(name="registry_probe.here"))
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    # A retry from a worker that had registry_probe.gone, reaching one that doesn't.
    result = dispatch_module.dispatch.apply(
        args=[envelope], kwargs={"consumers": ["registry_probe.gone", "registry_probe.here"]}
    )

    assert result.successful()
    assert tries == ["registry_probe.here"]
    [(name, details)] = sent.parked
    assert (name, details["attempts"]) == ("registry_probe.gone", 0)
    assert details["error"].startswith(
        f"Dispatch couldn't send the event to registry_probe.gone: it failed {tasks.MAX_RETRIES + 1} times.\n"
    )
    assert (
        "LookupError: registry_probe.gone doesn't subscribe to registry_probe.noticed on this worker"
        in details["error"]
    )


def test_dispatch_parks_every_consumer_it_cant_reach_then_fails_if_a_dead_letter_cant_be_written(monkeypatch):
    sent = Sent(monkeypatch)
    sends_failing(monkeypatch, failures=lambda consumer, attempt: True)
    subscribe(Noticed)(a_consumer(name="registry_probe.one"))
    subscribe(Noticed)(a_consumer(name="registry_probe.two"))
    envelope = Noticed(aggregate_type="probe", aggregate_id="1").to_envelope()

    def park_or_log(name, envelope, **details):
        if name == "registry_probe.one":
            raise RuntimeError("the database is down too")
        sent.parked.append((name, details))

    monkeypatch.setattr(dispatch_module, "park_or_log", park_or_log)

    result = dispatch_module.dispatch.apply(args=[envelope])

    assert result.failed()
    assert [name for name, _ in sent.parked] == ["registry_probe.two"]
    assert "the database is down too" in str(result.result)
