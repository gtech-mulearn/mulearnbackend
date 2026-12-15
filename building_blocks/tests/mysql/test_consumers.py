"""Consumers on MySQL: the inbox, retries, dead letters and versions (issue 0062).

The handler's work and the inbox row must commit or roll back together, which needs real
transactions, so these tests are transaction=True. inbox_record, dead_letter and outbox_event are
unmanaged, so Django's flush skips them: each test starts and ends with them empty (this is the
throwaway test database). Deliveries run eagerly (Task.apply), retries included; no worker or broker.
"""

import logging
import threading
import time
from dataclasses import dataclass

import pytest
from celery import current_app
from django.db import DatabaseError, IntegrityError, connection, connections
from kombu.exceptions import OperationalError as BrokerError

from building_blocks import clock
from building_blocks.messaging import consumer as consumer_module
from building_blocks.messaging import dispatch as dispatch_module
from building_blocks.messaging import outbox
from building_blocks.messaging.consumer import ATTEMPTS, consumer
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.messaging.models import DeadLetter, InboxRecord, OutboxEvent
from building_blocks.messaging.registry import subscribe
from building_blocks.observability.context import current_request_id, request_id
from building_blocks.persistence.command import current_owners

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

WAIT = 10


@dataclass(frozen=True)
class Happened(IntegrationEvent):
    EVENT_TYPE = "consumer_probe.happened"
    VERSION = 2
    PRODUCER = "consumer_probe"

    count: int


@dataclass(frozen=True)
class Followed(IntegrationEvent):
    """What the recording consumer publishes, so its work is a row in the same transaction."""

    EVENT_TYPE = "consumer_probe.followed"
    VERSION = 1
    PRODUCER = "consumer_probe"


class Probe:
    def __init__(self):
        self.reset()

    def reset(self):
        self.calls, self.fail_first, self.owners, self.in_transaction = 0, 0, [], []
        self.entered, self.release = threading.Event(), None


probe = Probe()


@subscribe(Happened)
@consumer("consumer_probe.record", queue="projections")
def record(envelope):
    probe.calls += 1
    probe.owners.append(current_owners())
    outbox.publish(Followed(aggregate_type="probe", aggregate_id=envelope["id"]), causation_id=envelope["id"])
    probe.entered.set()
    if probe.release is not None:
        assert probe.release.wait(WAIT)
    if probe.calls <= probe.fail_first:
        raise RuntimeError(f"failing call {probe.calls}")


@subscribe(Happened, accepts={1})
@consumer("consumer_probe.old_reader", queue="default")
def old_reader(envelope):
    probe.calls += 1


@consumer("consumer_probe.always_fails", queue="default")
def always_fails(envelope):
    probe.calls += 1
    outbox.publish(Followed(aggregate_type="probe", aggregate_id=envelope["id"]))
    raise RuntimeError(f"boom on call {probe.calls}")


@consumer("consumer_probe.external", queue="integrations", external=True)
def external(envelope):
    probe.calls += 1
    probe.in_transaction.append(connection.in_atomic_block)
    if probe.calls <= probe.fail_first:
        raise ConnectionError("the far end is down")


def tables():
    InboxRecord.objects.filter(consumer__startswith="consumer_probe.").delete()
    DeadLetter.objects.filter(consumer__startswith="consumer_probe.").delete()
    OutboxEvent.objects.filter(type__startswith="consumer_probe.").delete()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    probe.reset()
    tables()
    monkeypatch.setattr(consumer_module, "backoff", lambda retries: 0)
    yield
    tables()


def envelope(count=1, **changes):
    return {**Happened(aggregate_type="probe", aggregate_id=f"p-{count}", count=count).to_envelope(), **changes}


def inbox(name):
    return list(InboxRecord.objects.filter(consumer=name).values_list("event_id", flat=True))


def followed():
    return OutboxEvent.objects.filter(type="consumer_probe.followed").count()


# ── the inbox ───────────────────────────────────────────────────────────────


def test_an_event_delivered_twice_is_handled_once():
    event = envelope()

    first = record.apply(args=[event]).get()
    second = record.apply(args=[event]).get()

    assert (first, second) == ("handled", "duplicate")
    assert probe.calls == 1
    assert inbox("consumer_probe.record") == [event["id"]]
    assert followed() == 1


def test_the_handlers_work_and_its_inbox_row_roll_back_together():
    probe.fail_first = 1
    event = envelope()

    assert record.apply(args=[event]).get() == "handled"

    # The failed first call published too; that row went with its inbox row.
    assert probe.calls == 2
    assert followed() == 1
    assert inbox("consumer_probe.record") == [event["id"]]


def test_an_inbox_insert_that_fails_for_another_reason_is_a_failure_not_a_duplicate(monkeypatch):
    def broken(**fields):
        raise IntegrityError("not a duplicate: the row was never written")

    monkeypatch.setattr(InboxRecord.objects, "create", broken)

    assert record.apply(args=[envelope()]).get() == "dead_letter"

    assert probe.calls == 0
    assert "not a duplicate" in DeadLetter.objects.get(consumer="consumer_probe.record").error


def test_the_handler_runs_as_a_command_of_the_consumers_module():
    record.apply(args=[envelope()]).get()

    assert probe.owners == [("consumer_probe",)]


def test_a_delivery_arriving_while_the_first_runs_waits_then_does_nothing():
    probe.release = threading.Event()
    event = envelope()
    results = {}

    def deliver(label):
        try:
            results[label] = record.apply(args=[event]).get()
        finally:
            connections.close_all()

    first = threading.Thread(target=deliver, args=("first",))
    first.start()
    assert probe.entered.wait(WAIT)
    second = threading.Thread(target=deliver, args=("second",))
    second.start()
    assert lock_wait_seen(), "the second delivery never waited on the first's inbox row"
    probe.release.set()
    first.join(WAIT)
    second.join(WAIT)

    assert results == {"first": "handled", "second": "duplicate"}
    assert probe.calls == 1
    assert followed() == 1


def lock_wait_seen() -> bool:
    deadline = time.monotonic() + WAIT
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute("SELECT COUNT(*) FROM information_schema.innodb_trx WHERE trx_state = 'LOCK WAIT'")
            if cursor.fetchone()[0]:
                return True
            # InnoDB refreshes innodb_trx only once it has gone unread for 0.1 s: polling faster
            # reads the same stale snapshot forever.
            time.sleep(0.2)
    return False


def test_the_events_correlation_id_is_the_request_id_while_it_is_handled():
    event = envelope(correlationid="req_probe")

    record.apply(args=[event]).get()

    published = OutboxEvent.objects.get(type="consumer_probe.followed").envelope
    assert (published["correlationid"], published["causationid"]) == ("req_probe", event["id"])


def test_the_request_id_is_restored_after_a_delivery():
    token = request_id.set("req_worker")
    try:
        record.apply(args=[envelope(correlationid="req_probe")]).get()

        assert current_request_id() == "req_worker"
    finally:
        request_id.reset(token)


# ── retries and dead letters ────────────────────────────────────────────────


def test_a_handler_that_always_fails_is_parked_after_the_last_attempt():
    event = envelope()

    assert always_fails.apply(args=[event]).get() == "dead_letter"

    parked = DeadLetter.objects.get(consumer="consumer_probe.always_fails")
    assert probe.calls == ATTEMPTS == 8
    assert parked.attempts == ATTEMPTS
    assert parked.envelope == event
    assert parked.event_id == event["id"]
    assert "RuntimeError: boom on call 8" in parked.error  # the last error, not an earlier one
    assert parked.resolved_at is None
    assert inbox("consumer_probe.always_fails") == []
    assert followed() == 0  # no attempt's work committed


def test_a_parked_delivery_repeated_is_parked_once():
    event = envelope()

    always_fails.apply(args=[event]).get()
    always_fails.apply(args=[event]).get()

    assert DeadLetter.objects.filter(consumer="consumer_probe.always_fails").count() == 1


def test_a_delivery_failing_again_after_its_dead_letter_was_resolved_is_parked_again():
    event = envelope()
    always_fails.apply(args=[event]).get()
    DeadLetter.objects.filter(consumer="consumer_probe.always_fails").update(resolved_at=clock.now())

    always_fails.apply(args=[event]).get()

    assert DeadLetter.objects.filter(consumer="consumer_probe.always_fails", resolved_at__isnull=True).count() == 1
    assert DeadLetter.objects.filter(consumer="consumer_probe.always_fails").count() == 2


def test_retries_wait_longer_each_time(monkeypatch):
    countdowns = []
    registered = current_app.tasks[always_fails.name]
    original = registered.retry

    def retry(*args, **kwargs):
        countdowns.append(kwargs["countdown"])
        return original(*args, **kwargs)

    monkeypatch.setattr(consumer_module, "backoff", lambda retries: 2 ** (retries + 1))
    monkeypatch.setattr(registered, "retry", retry)

    always_fails.apply(args=[envelope()]).get()

    assert countdowns == [2, 4, 8, 16, 32, 64, 128]


def test_a_delivery_whose_retry_the_broker_refuses_is_parked(monkeypatch):
    def refused(*args, **kwargs):
        raise BrokerError("the broker is down")

    monkeypatch.setattr(current_app.tasks[always_fails.name], "retry", refused)

    assert always_fails.apply(args=[envelope()]).get() == "dead_letter"

    parked = DeadLetter.objects.get(consumer="consumer_probe.always_fails")
    assert probe.calls == 1
    assert parked.attempts == 1
    assert "RuntimeError: boom on call 1" in parked.error
    assert "The retry couldn't be sent: OperationalError('the broker is down')" in parked.error


def test_a_dead_letter_that_cant_be_written_leaves_a_critical_log_line_with_the_envelope(monkeypatch, caplog):
    def unwritable(*args, **kwargs):
        raise DatabaseError("the database is down")

    monkeypatch.setattr(consumer_module, "park", unwritable)
    event = envelope()

    with caplog.at_level(logging.CRITICAL, logger=consumer_module.logger.name):
        result = always_fails.apply(args=[event])

    assert result.failed()
    (line,) = [record for record in caplog.records if record.levelno == logging.CRITICAL]
    # The message alone carries it all, since LOG_FORMAT=text writes only the message.
    assert line.getMessage() == (
        "dead letter not written (alert dead_letter_lost): consumer consumer_probe.always_fails lost event"
        f" {event['id']}, envelope {event}"
    )
    assert (line.alert, line.envelope) == ("dead_letter_lost", event)


# ── versions ────────────────────────────────────────────────────────────────


def sent_by_dispatch(monkeypatch):
    """Run dispatch's sends at once, as a worker would on the consumer's queue."""
    sent = []

    def apply_async(task, args):
        sent.append(task.name)
        return task.apply(args=args)

    monkeypatch.setattr(
        consumer_module.ConsumerTask, "apply_async", lambda self, args=None, **options: apply_async(self, args)
    )
    return sent


def test_a_version_a_subscriber_doesnt_take_is_parked_without_calling_it(monkeypatch):
    sent = sent_by_dispatch(monkeypatch)
    event = envelope()  # v2; old_reader takes v1 only

    dispatch_module.dispatch.apply(args=[event]).get()

    parked = DeadLetter.objects.get(consumer="consumer_probe.old_reader")
    assert sent == ["consumers.consumer_probe.record"]
    assert probe.calls == 1  # record's, not old_reader's
    assert parked.attempts == 0
    assert parked.envelope == event
    assert "takes consumer_probe.happened v1, not v2" in parked.error


def test_dispatch_repeated_parks_once_and_handles_once(monkeypatch):
    sent_by_dispatch(monkeypatch)
    event = envelope()

    dispatch_module.dispatch.apply(args=[event]).get()
    dispatch_module.dispatch.apply(args=[event]).get()

    assert DeadLetter.objects.filter(consumer="consumer_probe.old_reader").count() == 1
    assert probe.calls == 1


# ── external consumers ──────────────────────────────────────────────────────


def test_an_external_handler_runs_outside_any_transaction_and_is_recorded_after():
    event = envelope()

    assert external.apply(args=[event]).get() == "handled"
    assert external.apply(args=[event]).get() == "duplicate"

    assert probe.in_transaction == [False]
    assert inbox("consumer_probe.external") == [event["id"]]


def test_an_external_handler_that_fails_is_not_recorded_and_runs_again():
    probe.fail_first = 2
    event = envelope()

    assert external.apply(args=[event]).get() == "handled"

    assert probe.calls == 3
    assert inbox("consumer_probe.external") == [event["id"]]
