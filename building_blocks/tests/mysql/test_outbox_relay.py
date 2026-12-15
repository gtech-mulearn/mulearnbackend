"""The outbox relay on MySQL: claim, send, mark, and several relays at once (issue 0061).

Rows must be committed to be seen across connections, so these tests are transaction=True. Django's
flush covers managed tables only and outbox_event is unmanaged, so each test starts and ends with
an empty outbox (this is the throwaway test database). Every thread closes its own connection.
"""

import logging
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import OperationalError, connection, transaction

from building_blocks import clock
from building_blocks.messaging import dispatch as dispatch_module
from building_blocks.messaging import outbox, relay
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.messaging.models import OutboxEvent

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

WAIT = 10  # seconds a thread waits for the other before the test fails
LOCK_NOWAIT = 3572  # MySQL ER_LOCK_NOWAIT: a NOWAIT lock request found the row locked


@dataclass(frozen=True)
class Relayed(IntegrationEvent):
    EVENT_TYPE = "relay_probe.relayed"
    VERSION = 1
    PRODUCER = "relay_probe"

    count: int


@pytest.fixture(autouse=True)
def empty_outbox():
    OutboxEvent.objects.all().delete()
    yield
    OutboxEvent.objects.all().delete()


def add(count: int) -> list[str]:
    """Commit ``count`` events, one transaction each; return their event ids, oldest first."""
    ids = []
    for number in range(count):
        event = Relayed(aggregate_type="probe", aggregate_id=f"p-{number}", count=number)
        with transaction.atomic():
            outbox.publish(event)
        ids.append(event.event_id)
    return ids


def row(event_id: str) -> OutboxEvent:
    return OutboxEvent.objects.get(event_id=event_id)


def expire_claims() -> None:
    OutboxEvent.objects.filter(published_at__isnull=True).update(claimed_until=clock.now() - timedelta(seconds=1))


class Recorder:
    """A send that records each event id, optionally failing for some."""

    def __init__(self, fail_for=(), always_fail=False, pause=0.0):
        self.sent, self.tried = [], []
        self.fail_for, self.always_fail, self.pause = set(fail_for), always_fail, pause
        self._lock = threading.Lock()

    def __call__(self, outbox_row: OutboxEvent) -> None:
        with self._lock:
            self.tried.append(outbox_row.event_id)
        if self.always_fail or outbox_row.event_id in self.fail_for:
            raise ConnectionError("the broker is away")
        time.sleep(self.pause)
        with self._lock:
            self.sent.append(outbox_row.event_id)


def in_a_thread(target):
    """Run target() in a thread with its own connection; return what it returned, or raise what it raised."""
    result = {}

    def run():
        try:
            result["value"] = target()
        except BaseException as error:  # re-raised in the test's thread
            result["error"] = error
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(WAIT)
    assert not thread.is_alive(), "the thread didn't finish"
    if "error" in result:
        raise result["error"]
    return result.get("value")


def locked_elsewhere(row_id: int) -> bool:
    """Whether another connection holds a lock on the row: one more connection asks with NOWAIT."""

    def probe():
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT id FROM outbox_event WHERE id = %s FOR UPDATE NOWAIT", [row_id])
            return False
        except OperationalError as error:
            if error.args[0] == LOCK_NOWAIT:
                return True
            raise

    return in_a_thread(probe)


# ── claim, send, mark ───────────────────────────────────────────────────────


def test_a_relay_sends_due_rows_oldest_first_and_marks_them():
    events = add(3)
    send = Recorder()

    assert relay.relay_once(send=send) == 3

    assert send.sent == events
    for event_id in events:
        sent = row(event_id)
        assert sent.published_at is not None and sent.attempts == 1
    assert relay.relay_once(send=send) == 0
    assert send.sent == events


def test_published_rows_and_rows_claimed_by_another_relay_are_not_due():
    published, claimed, expired, never_claimed = add(4)
    OutboxEvent.objects.filter(event_id=published).update(published_at=clock.now())
    OutboxEvent.objects.filter(event_id=claimed).update(claimed_until=clock.now() + timedelta(seconds=30))
    OutboxEvent.objects.filter(event_id=expired).update(claimed_until=clock.now() - timedelta(seconds=1))
    send = Recorder()

    assert relay.relay_once(send=send) == 2

    assert send.sent == [expired, never_claimed]
    assert row(claimed).published_at is None


def test_a_batch_takes_the_oldest_rows_only():
    events = add(5)
    send = Recorder()

    assert relay.relay_once(batch=2, send=send) == 2

    assert send.sent == events[:2]
    assert [row(event_id).claimed_until for event_id in events[2:]] == [None, None, None]


def test_rows_are_claimed_and_committed_before_they_are_sent_and_marked_only_after():
    events = add(2)
    seen = []

    def send(outbox_row):
        # Read from another connection: only committed state is visible there.
        seen.append(
            in_a_thread(lambda: OutboxEvent.objects.values_list("claimed_until", "published_at").get(id=outbox_row.id))
        )

    relay.relay_once(send=send)

    assert len(seen) == 2
    assert all(claimed_until is not None and published_at is None for claimed_until, published_at in seen)
    assert all(row(event_id).published_at is not None for event_id in events)


def test_no_row_lock_is_held_while_sending():
    add(3)
    locked = []

    relay.relay_once(send=lambda outbox_row: locked.append(locked_elsewhere(outbox_row.id)))

    assert locked == [False, False, False]


def test_the_lock_probe_sees_a_lock():
    (event_id,) = add(1)
    with transaction.atomic():
        OutboxEvent.objects.select_for_update().get(event_id=event_id)

        assert locked_elsewhere(row(event_id).id)


def test_relay_once_refuses_to_run_inside_a_transaction():
    add(1)
    send = Recorder()

    with pytest.raises(relay.InTransaction), transaction.atomic():
        relay.relay_once(send=send)

    assert send.tried == []
    assert OutboxEvent.objects.get().claimed_until is None


# ── failures ────────────────────────────────────────────────────────────────


def test_a_failed_send_is_sent_again_once_its_claim_expires(caplog):
    first, failing, last = add(3)
    send = Recorder(fail_for=[failing])

    with caplog.at_level(logging.ERROR, logger=relay.logger.name):
        assert relay.relay_once(send=send) == 2

    assert send.sent == [first, last]
    kept = row(failing)
    assert kept.published_at is None and kept.claimed_until > clock.now() and kept.attempts == 1
    assert f"outbox event {failing} (relay_probe.relayed) wasn't sent, attempt 1" in caplog.text

    assert relay.relay_once(send=Recorder()) == 0  # still claimed

    expire_claims()
    retry = Recorder()
    assert relay.relay_once(send=retry) == 1
    assert retry.sent == [failing]
    assert row(failing).published_at is not None and row(failing).attempts == 2


def test_failed_sends_in_a_row_stop_the_pass_and_leave_every_row_claimed():
    events = add(5)
    send = Recorder(always_fail=True)

    assert relay.relay_once(send=send) == 0

    assert send.tried == events[: relay.MAX_FAILED_SENDS]
    for event_id in events:
        left = row(event_id)
        assert left.published_at is None and left.claimed_until > clock.now()


def test_failures_that_are_not_in_a_row_do_not_stop_the_pass():
    events = add(7)
    send = Recorder(fail_for=events[1::2])  # every other row, three in all

    assert relay.relay_once(send=send) == 4

    assert send.sent == events[0::2]


def test_a_row_another_relay_marked_keeps_its_time():
    (event_id,) = add(1)
    marked_at = clock.now() - timedelta(seconds=5)

    def send(outbox_row):
        # Another relay, whose claim expired first, sent and marked the same row meanwhile.
        in_a_thread(lambda: OutboxEvent.objects.filter(id=outbox_row.id).update(published_at=marked_at))

    assert relay.relay_once(send=send) == 1

    assert row(event_id).published_at == marked_at


def test_stopping_mid_pass_loses_nothing():
    events = add(5)
    send = Recorder()

    assert relay.relay_once(send=send, stop=lambda: len(send.sent) >= 2) == 2

    assert [row(event_id).published_at is not None for event_id in events] == [True, True, False, False, False]
    expire_claims()
    rest = Recorder()
    assert relay.relay_once(send=rest) == 3
    assert send.sent + rest.sent == events


def test_a_pass_stops_sending_before_its_claim_could_expire(monkeypatch):
    events = add(3)
    send = Recorder()
    seconds = iter([0.0, 0.0, 1000.0, 1000.0])  # the deadline, the first row, then far past the deadline
    monkeypatch.setattr(relay, "time", SimpleNamespace(monotonic=lambda: next(seconds)))

    assert relay.relay_once(send=send) == 1

    assert send.sent == events[:1]
    assert row(events[1]).published_at is None


def test_a_claim_whose_database_work_used_up_its_margin_sends_nothing(monkeypatch):
    add(2)
    real_claim = relay._claim

    def slow_claim(batch):
        rows = real_claim(batch)
        for claimed in rows:  # as if claiming and committing had taken 51 of the 60 s
            claimed.claimed_until = clock.now() + relay.CLAIM_MARGIN - timedelta(seconds=1)
        return rows

    monkeypatch.setattr(relay, "_claim", slow_claim)
    send = Recorder()

    assert relay.relay_once(send=send) == 0

    assert send.tried == []


# ── several relays ──────────────────────────────────────────────────────────


def test_a_relay_skips_rows_another_relay_is_claiming():
    events = add(4)
    claiming, release = threading.Event(), threading.Event()

    def other_relay():
        with transaction.atomic():
            list(OutboxEvent.objects.select_for_update().filter(event_id__in=events[:2]))
            claiming.set()
            assert release.wait(WAIT)

    other = threading.Thread(target=lambda: (other_relay(), connection.close()))
    other.start()
    try:
        assert claiming.wait(WAIT)
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION innodb_lock_wait_timeout = 2")  # waiting would fail, not hang
        send = Recorder()
        started = time.monotonic()

        assert relay.relay_once(send=send) == 2

        assert send.sent == events[2:]
        assert time.monotonic() - started < 2
    finally:
        release.set()
        other.join(WAIT)
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION innodb_lock_wait_timeout = DEFAULT")

    later = Recorder()
    assert relay.relay_once(send=later) == 2
    assert later.sent == events[:2]


@pytest.mark.parametrize("run", range(5))
def test_two_relays_at_once_never_send_a_row_twice(run):
    events = add(30)
    send = Recorder(pause=0.002)
    start = threading.Barrier(2, timeout=WAIT)

    def a_relay():
        start.wait()
        while relay.relay_once(batch=4, send=send):
            pass

    threads = [threading.Thread(target=lambda: (a_relay(), connection.close())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert not any(thread.is_alive() for thread in threads)

    assert sorted(send.sent) == sorted(events)  # each row once
    assert not OutboxEvent.objects.filter(published_at__isnull=True).exists()


# ── the broker and the lag ──────────────────────────────────────────────────


def test_the_default_send_dispatches_the_envelope_on_the_queue_mapped_for_its_type(monkeypatch):
    (default_event, mapped_event) = add(2)
    calls = []
    monkeypatch.setattr(dispatch_module.dispatch, "apply_async", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setitem(dispatch_module.QUEUE_BY_TYPE, "relay_probe.relayed", "projections")
    OutboxEvent.objects.filter(event_id=default_event).update(type="relay_probe.other")

    assert relay.relay_once() == 2

    assert [(call["args"][0]["id"], call["queue"]) for call in calls] == [
        (default_event, "default"),
        (mapped_event, "projections"),
    ]
    assert calls[1]["args"] == (row(mapped_event).envelope,)
    assert all(call["retry_policy"] == relay.SEND_RETRY_POLICY for call in calls)
    assert calls[0]["connection"] is calls[1]["connection"]  # one connection, reused
    assert calls[0]["connection"].transport_options["socket_timeout"] == relay.BROKER_TIMEOUT_SECONDS


def test_the_outbox_lag_is_the_age_of_the_oldest_unpublished_event():
    assert relay.outbox_lag_seconds() == 0.0

    oldest, newest = add(2)
    OutboxEvent.objects.filter(event_id=oldest).update(occurred_at=clock.now() - timedelta(seconds=120))

    assert 119 < relay.outbox_lag_seconds() < 130

    OutboxEvent.objects.update(published_at=clock.now())
    assert relay.outbox_lag_seconds() == 0.0
