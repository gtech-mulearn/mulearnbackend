"""safe_enqueue and enqueued tasks without a database (issue 0069): plain JSON arguments, a send
outside a transaction, dispatch sending a task the broker refused, and replay's checks. And
send_on_commit (issue 0070), which never stores a task.

After commit, on rollback, the outbox and the relay are in building_blocks/tests/mysql/test_safe_enqueue.py.
"""

import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from kombu.exceptions import OperationalError as BrokerError

from building_blocks import request_deadline, tasks
from building_blocks.messaging import dispatch as dispatch_module
from building_blocks.messaging import enqueue, relay, replay
from building_blocks.messaging.models import DeadLetter
from building_blocks.tasks import mu_task, safe_enqueue, send_on_commit


@mu_task("default", idempotent=True, name="enqueue_rules.record")
def record(*args, **kwargs):
    return None


class Broker:
    """record's sends: what reached the broker, and whether a send is refused."""

    def __init__(self, refuse=lambda attempt: False):
        self.sent, self.tries, self.refuse = [], 0, refuse

    def apply_async(self, args=None, kwargs=None, **options):
        self.options = options
        self.tries += 1
        if self.refuse(self.tries):
            raise BrokerError("the broker is down")
        self.sent.append((args, kwargs))


@pytest.fixture
def broker(monkeypatch):
    fake = Broker()
    monkeypatch.setattr(record, "apply_async", fake.apply_async)
    return fake


@pytest.fixture
def parked(monkeypatch):
    letters = []

    def park(name, envelope, **details):
        letters.append((name, details))

    monkeypatch.setattr(dispatch_module, "park", park)
    monkeypatch.setattr(dispatch_module, "park_or_log", park)
    return letters


def enqueued(task_name=record.name, args=("u-1",), kwargs=None) -> dict:
    event = enqueue.TaskEnqueue(
        aggregate_type="task", aggregate_id=task_name, task=task_name, args=list(args), kwargs=kwargs or {}
    )
    return event.to_envelope()


# ── safe_enqueue ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "args, kwargs, problem",
    [
        ((uuid.UUID(int=1),), {}, "args[0] is a UUID"),
        ((), {"when": datetime(2026, 12, 15, tzinfo=timezone.utc)}, "kwargs['when'] is a datetime"),
        (([1, {"amount": Decimal("1.5")}],), {}, "args[0][1]['amount'] is a Decimal"),
        (({1: "a"},), {}, "args[0] has the key 1"),
        ((float("nan"),), {}, "args[0] is nan"),
        (({"a"},), {}, "args[0] is a set"),
    ],
)
def test_a_value_that_isnt_plain_json_raises_at_the_call(broker, args, kwargs, problem):
    message = f"safe_enqueue(enqueue_rules.record): {problem}, which isn't plain JSON."

    with pytest.raises(TypeError, match=re.escape(message)):
        safe_enqueue(record, *args, **kwargs)

    assert broker.sent == []


def test_outside_a_transaction_the_task_is_sent_at_once_as_json(broker):
    safe_enqueue(record, ("a", 1), None, True, 1.5, ids=["u-1"], nested={"k": (2, 3)})

    assert broker.sent == [([["a", 1], None, True, 1.5], {"ids": ["u-1"], "nested": {"k": [2, 3]}})]
    # Over the relay's bounded connection, so a hung broker can't hold the request.
    assert broker.options["retry_policy"] == relay.SEND_RETRY_POLICY
    assert broker.options["connection"].connect_timeout == relay.BROKER_TIMEOUT_SECONDS


def test_a_broker_that_never_answers_fails_the_send_in_seconds_and_the_task_is_stored(monkeypatch, silent_broker):
    stored, outcome = [], {}
    monkeypatch.setattr(enqueue, "store", lambda name, args, kwargs: stored.append((name, args, kwargs)) or "e-1")

    def call():
        # The connection is per thread: this thread's points at the silent server.
        relay._broker.connection = relay.broker_connection(silent_broker)
        started = time.monotonic()
        safe_enqueue(record, "u-1")
        outcome["seconds"] = time.monotonic() - started
        outcome["kept"] = getattr(relay._broker, "connection", None)

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    caller.join(30)

    assert not caller.is_alive(), "safe_enqueue was still waiting on the broker after 30 s"
    assert outcome["seconds"] < relay.LONGEST_SEND_SECONDS + 1
    assert stored == [("enqueue_rules.record", ["u-1"], {})]
    assert outcome["kept"] is None  # the next send connects afresh


# ── a sent task is a change (issue 0033, building_blocks/request_deadline.py) ──


@contextmanager
def in_a_read(left):
    """Inside a GET with ``left`` seconds to its deadline."""
    token = request_deadline._budget.set(request_deadline._Budget(ends_at=time.monotonic() + left, stoppable=True))
    try:
        yield request_deadline._budget.get()
    finally:
        request_deadline._budget.reset(token)


@pytest.mark.parametrize("send", [safe_enqueue, send_on_commit], ids=["safe_enqueue", "send_on_commit"])
def test_a_read_that_sends_a_task_runs_to_the_end_from_then(broker, send):
    with in_a_read(5) as budget:
        send(record, "u-1")

        assert budget.changed is True
        assert request_deadline.time_to_stop() is None

    assert broker.sent == [(["u-1"], {})]


@pytest.mark.parametrize("send", [safe_enqueue, send_on_commit], ids=["safe_enqueue", "send_on_commit"])
def test_a_read_whose_time_is_up_is_stopped_before_it_sends_a_task(broker, send):
    # Its client retries the 503: a task sent now would be sent twice.
    with in_a_read(-1) as budget, pytest.raises(request_deadline.RequestStopped):
        send(record, "u-1")

    assert broker.sent == []
    assert budget.changed is False


# ── send_on_commit ──────────────────────────────────────────────────────────


def test_send_on_commit_outside_a_transaction_sends_at_once_over_the_bounded_connection(broker):
    send_on_commit(record, "a-token", ("u", 1), scope={"k": (2,)})

    assert broker.sent == [(["a-token", ["u", 1]], {"scope": {"k": [2]}})]
    assert broker.options["retry_policy"] == relay.SEND_RETRY_POLICY
    assert broker.options["connection"].connect_timeout == relay.BROKER_TIMEOUT_SECONDS


def test_send_on_commit_raises_the_brokers_refusal_and_stores_nothing(monkeypatch):
    fake = Broker(refuse=lambda attempt: True)
    monkeypatch.setattr(record, "apply_async", fake.apply_async)
    stored = []
    monkeypatch.setattr(enqueue, "store", lambda name, args, kwargs: stored.append(name) or "e-1")

    with pytest.raises(BrokerError, match="the broker is down"):
        send_on_commit(record, "a-token")

    assert fake.tries == 1 and fake.sent == [] and stored == []


def test_send_on_commit_takes_plain_json_only_and_says_so():
    message = "send_on_commit(enqueue_rules.record): args[1] is a UUID, which isn't plain JSON."

    with pytest.raises(TypeError, match=re.escape(message)):
        send_on_commit(record, "a-token", uuid.UUID(int=1))


def test_an_enqueued_task_is_an_internal_event_on_the_default_queue():
    envelope = enqueued(args=["u-1", 2], kwargs={"flag": True})

    assert envelope["type"] == "org.mulearn.internal.task_enqueue.v1"
    assert (envelope["source"], envelope["subject"]) == ("/mulearn/internal", "task:enqueue_rules.record")
    assert envelope["data"] == {"task": "enqueue_rules.record", "args": ["u-1", 2], "kwargs": {"flag": True}}
    assert dispatch_module.queue_for(enqueue.TASK_ENQUEUE) == "default"


# ── dispatch ────────────────────────────────────────────────────────────────


def test_dispatch_sends_the_task_an_enqueued_event_names(broker, parked):
    dispatch_module.dispatch.run(enqueued(args=["u-1", 2], kwargs={"flag": True}))

    assert broker.sent == [(["u-1", 2], {"flag": True})]
    assert parked == []


def test_dispatch_retries_a_task_it_cant_send_then_parks_it(monkeypatch, parked):
    broker = Broker(refuse=lambda attempt: True)
    monkeypatch.setattr(record, "apply_async", broker.apply_async)

    result = dispatch_module.dispatch.apply(args=[enqueued()])

    assert result.successful()
    assert broker.tries == tasks.MAX_RETRIES + 1
    [(name, details)] = parked
    assert (name, details["attempts"]) == ("internal.task_enqueue", 0)
    assert details["error"].startswith(
        f"Dispatch couldn't send the event to internal.task_enqueue: it failed {tasks.MAX_RETRIES + 1} times.\n"
    )


def test_a_task_the_worker_doesnt_have_is_retried_then_parked(parked):
    result = dispatch_module.dispatch.apply(args=[enqueued(task_name="enqueue_rules.gone")])

    assert result.successful()
    [(name, details)] = parked
    assert name == "internal.task_enqueue"
    assert "NotRegistered: 'enqueue_rules.gone'" in details["error"]


def test_a_retry_that_reaches_the_broker_sends_the_task_once(monkeypatch, parked):
    broker = Broker(refuse=lambda attempt: attempt == 1)
    monkeypatch.setattr(record, "apply_async", broker.apply_async)

    dispatch_module.dispatch.apply(args=[enqueued()])

    assert broker.sent == [(["u-1"], {})]
    assert parked == []


# ── replay ──────────────────────────────────────────────────────────────────


def letter(envelope) -> DeadLetter:
    return DeadLetter(id=7, consumer=enqueue.TASK_ENQUEUE, event_id=envelope["id"], envelope=envelope, attempts=0)


def test_a_parked_task_can_be_replayed_while_the_task_exists():
    assert replay.why_not(letter(enqueued())) is None
    assert replay.why_not(letter(enqueued(task_name="enqueue_rules.gone"))) == (
        "there is no task called enqueue_rules.gone"
    )


def test_a_parked_task_whose_envelope_names_no_task_is_skipped():
    envelope = {**enqueued(), "data": {}}

    assert replay.why_not(letter(envelope)) == "its envelope names no task (KeyError('task'))"
