"""safe_enqueue on MySQL (issue 0069): after commit, never on rollback, and the outbox when the
broker is down. send_on_commit (issue 0070): after commit, never on rollback, and never the outbox.

The transaction tests run inside the test's transaction and run its on_commit callbacks
(django_capture_on_commit_callbacks). The outbox tests commit for real, so they are
transaction=True; outbox_event and dead_letter are unmanaged, so Django's flush skips them and each
of those tests starts and ends with neither holding a row of its own.
"""

import logging
import time
from contextlib import contextmanager
from io import StringIO

import pytest
from celery import current_app
from django.core.management import call_command
from django.db import DatabaseError, transaction
from kombu.exceptions import OperationalError as BrokerError

from building_blocks import request_deadline
from building_blocks.messaging import dispatch as dispatch_module
from building_blocks.messaging import enqueue, outbox, relay
from building_blocks.messaging.models import DeadLetter, OutboxEvent
from building_blocks.tasks import mu_task, safe_enqueue, send_on_commit

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]
COMMITTED = pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])


@mu_task("default", idempotent=True, name="enqueue_probe.record")
def record(*args, **kwargs):
    return None


class Broker:
    """record's sends: what reached the broker, and how many sends it refuses first."""

    def __init__(self):
        self.sent, self.refuse = [], 0

    def apply_async(self, args=None, kwargs=None, **options):
        if self.refuse:
            self.refuse -= 1
            raise BrokerError("the broker is down")
        self.sent.append((args, kwargs))


@pytest.fixture
def broker(monkeypatch):
    fake = Broker()
    monkeypatch.setattr(record, "apply_async", fake.apply_async)
    return fake


@pytest.fixture
def empty_outbox():
    """The relay sends every due row, so it runs on an empty outbox (the throwaway test database)."""
    OutboxEvent.objects.all().delete()
    DeadLetter.objects.filter(consumer=enqueue.TASK_ENQUEUE).delete()
    yield
    OutboxEvent.objects.all().delete()
    DeadLetter.objects.filter(consumer=enqueue.TASK_ENQUEUE).delete()


def stored() -> list[OutboxEvent]:
    return list(OutboxEvent.objects.filter(type=enqueue.TASK_ENQUEUE, subject=f"task:{record.name}"))


def dispatch_at_once(monkeypatch):
    """The relay's sends to dispatch run it at once, as a worker on its queue would; no broker."""
    monkeypatch.setattr(
        dispatch_module.dispatch,
        "apply_async",
        lambda args=None, kwargs=None, **options: dispatch_module.dispatch.apply(args=args, kwargs=kwargs),
    )


# ── commit and rollback ─────────────────────────────────────────────────────


def test_inside_a_transaction_the_task_is_sent_once_after_commit(broker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            safe_enqueue(record, "u-1", 2, flag=True)
            assert broker.sent == []

    assert broker.sent == [(["u-1", 2], {"flag": True})]


def test_a_rollback_sends_nothing(broker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(RuntimeError), transaction.atomic():
            safe_enqueue(record, "u-1")
            raise RuntimeError("the request failed")

    assert callbacks == [] and broker.sent == []


def test_the_arguments_are_taken_at_the_call(broker, django_capture_on_commit_callbacks):
    ids = ["u-1"]
    with django_capture_on_commit_callbacks(execute=True):
        safe_enqueue(record, ids, pair=("a", 1))
        ids.append("u-2")

    assert broker.sent == [([["u-1"]], {"pair": ["a", 1]})]


def test_when_the_outbox_insert_fails_too_the_call_raises_and_logs_the_task_lost(
    broker, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    broker.refuse = 1

    def database_down(event, **options):
        raise DatabaseError("the database is down")

    monkeypatch.setattr(outbox, "publish", database_down)

    with pytest.raises(DatabaseError, match="the database is down"):
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                safe_enqueue(record, "u-1")

    assert broker.sent == []
    [line] = [entry for entry in caplog.records if entry.levelno == logging.CRITICAL]
    assert line.getMessage() == (
        "task enqueue_probe.record lost: the broker refused it (OperationalError('the broker is down'))"
        " and the outbox insert failed"
    )


def test_send_on_commit_sends_once_after_commit_and_nothing_on_rollback(broker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(RuntimeError), transaction.atomic():
            send_on_commit(record, "rolled-back")
            raise RuntimeError("the request failed")
    assert callbacks == []

    token = ["a-token"]
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            send_on_commit(record, token, "u-1")
            token.append("changed")
            assert broker.sent == []

    assert broker.sent == [([["a-token"], "u-1"], {})]


# ── in a request with a deadline (issue 0033) ───────────────────────────────


@contextmanager
def in_a_read(left: float):
    """Inside a GET with ``left`` seconds to its deadline."""
    token = request_deadline._budget.set(request_deadline._Budget(ends_at=time.monotonic() + left, stoppable=True))
    try:
        yield request_deadline._budget.get()
    finally:
        request_deadline._budget.reset(token)


@pytest.mark.parametrize("send", [safe_enqueue, send_on_commit], ids=["safe_enqueue", "send_on_commit"])
def test_a_read_counts_as_changed_when_it_arranges_a_send_not_at_commit(
    broker, send, django_capture_on_commit_callbacks
):
    with in_a_read(5) as budget, django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            send(record, "u-1")
            assert budget.changed is True
            assert broker.sent == []

    assert broker.sent == [(["u-1"], {})]


@pytest.mark.parametrize("send", [safe_enqueue, send_on_commit], ids=["safe_enqueue", "send_on_commit"])
def test_a_read_whose_time_is_up_is_stopped_inside_its_transaction_which_rolls_back(
    broker, send, django_capture_on_commit_callbacks
):
    # Stopped at commit instead, the stop would come after the COMMIT, and Django would skip the
    # transaction's other callbacks, robust ones too.
    ran = []
    with in_a_read(-1) as budget, django_capture_on_commit_callbacks(execute=True) as callbacks:
        with pytest.raises(request_deadline.RequestStopped), transaction.atomic():
            transaction.on_commit(lambda: ran.append("an earlier callback"), robust=True)
            send(record, "u-1")
            ran.append("the code after the send")

    assert ran == []
    assert callbacks == []
    assert broker.sent == []
    assert budget.changed is False


# ── the outbox ──────────────────────────────────────────────────────────────


@COMMITTED
def test_a_task_the_broker_refuses_at_commit_goes_in_the_outbox_and_the_relay_sends_it(
    broker, monkeypatch, caplog, empty_outbox
):
    broker.refuse = 1
    with transaction.atomic():
        safe_enqueue(record, "u-1", 2, flag=True)

    [row] = stored()
    assert row.published_at is None
    assert row.envelope["type"] == "org.mulearn.internal.task_enqueue.v1"
    assert row.envelope["data"] == {"task": record.name, "args": ["u-1", 2], "kwargs": {"flag": True}}
    assert f"it is in the outbox as event {row.event_id} and is sent later" in caplog.text
    assert broker.sent == []

    dispatch_at_once(monkeypatch)
    assert relay.relay_once() == 1

    assert broker.sent == [(["u-1", 2], {"flag": True})]
    row.refresh_from_db()
    assert row.published_at is not None


@COMMITTED
def test_send_on_commit_raises_a_refusal_at_commit_from_the_committing_block_and_stores_nothing(broker, empty_outbox):
    broker.refuse = 1
    with pytest.raises(BrokerError, match="the broker is down"), transaction.atomic():
        send_on_commit(record, "a-token", "u-1")

    # The outbox started empty (empty_outbox) and nothing was written to it.
    assert OutboxEvent.objects.count() == 0 and broker.sent == []


@COMMITTED
def test_outside_a_transaction_a_refused_task_goes_in_the_outbox_at_once(broker, empty_outbox):
    broker.refuse = 1

    safe_enqueue(record, "u-1")

    [row] = stored()
    assert row.envelope["data"]["args"] == ["u-1"]


@COMMITTED
def test_a_task_dispatch_couldnt_send_is_parked_and_replaying_it_sends_it_and_resolves_it(
    broker, monkeypatch, empty_outbox
):
    broker.refuse = 100
    monkeypatch.setattr(dispatch_module, "backoff", lambda retries: 0)
    with transaction.atomic():
        safe_enqueue(record, "u-1")
    dispatch_at_once(monkeypatch)
    relay.relay_once()

    letter = DeadLetter.objects.get(consumer=enqueue.TASK_ENQUEUE)
    assert (letter.event_id, letter.attempts, letter.resolved_at) == (stored()[0].event_id, 0, None)
    assert broker.sent == []

    # A worker's modules: this file's task is registered already; the rest aren't in available_apps.
    monkeypatch.setattr(current_app.loader, "import_default_modules", lambda: None)
    broker.refuse = 0
    out = StringIO()
    call_command("replay_dead_letters", "--consumer", enqueue.TASK_ENQUEUE, stdout=out)

    assert "Sent 1 of 1 open dead letters; 0 skipped, 0 not sent." in out.getvalue()
    assert broker.sent == [(["u-1"], {})]
    letter.refresh_from_db()
    assert letter.resolved_at is not None
