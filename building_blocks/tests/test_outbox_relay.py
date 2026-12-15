"""The outbox relay's loop, the dispatch task and the queue mapping, without a database (issue 0061).

The claim, send and mark steps need MySQL (building_blocks/tests/mysql/test_outbox_relay.py).
"""

import logging
import os
import signal
import socket
import threading
import time
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError, transaction
from kombu.exceptions import OperationalError as BrokerError

from building_blocks.management.commands import outbox_relay
from building_blocks.messaging import dispatch as dispatch_module
from building_blocks.messaging import relay
from building_blocks.messaging.models import OutboxEvent
from building_blocks.tasks import MuTask

ENVELOPE = {
    "specversion": "1.0",
    "id": "01936b2e-5b7e-7c2a-9d1e-3f4a5b6c7d8e",
    "source": "/mulearn/relay_probe",
    "type": "org.mulearn.relay_probe.relayed.v1",
    "subject": "probe:p-1",
    "time": "2026-12-15T09:30:12.481Z",
}


# ── relay_once ──────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_relay_once_refuses_to_run_inside_a_transaction_before_any_query(django_assert_num_queries):
    assert transaction.get_connection().in_atomic_block  # the test's own transaction

    with django_assert_num_queries(0), pytest.raises(relay.InTransaction):
        relay.relay_once()


@pytest.mark.parametrize("batch", [0, -1, True, 1.5, "200"])
def test_a_batch_is_a_whole_number_of_rows(batch):
    with pytest.raises(ValueError, match="batch is a whole number"):
        relay.relay_once(batch)


# ── the broker ──────────────────────────────────────────────────────────────


@pytest.fixture
def silent_broker():
    """A broker URL whose server accepts connections and never answers, as a hung Redis does."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.2)
    held, closing = [], threading.Event()

    def accept():
        while not closing.is_set():
            try:
                held.append(server.accept()[0])
            except TimeoutError:
                continue
            except OSError:
                return

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield f"redis://127.0.0.1:{server.getsockname()[1]}/0"
    closing.set()
    thread.join(2)
    for connection in held:
        connection.close()
    server.close()


def test_the_relay_s_broker_connection_bounds_every_wait_and_keeps_the_project_s_options():
    connection = relay.broker_connection()
    try:
        assert connection.connect_timeout == relay.BROKER_TIMEOUT_SECONDS
        options = connection.transport_options
        assert options["socket_timeout"] == options["socket_connect_timeout"] == relay.BROKER_TIMEOUT_SECONDS
        project = dispatch_module.dispatch.app.conf.broker_transport_options
        assert options["visibility_timeout"] == project["visibility_timeout"]
    finally:
        connection.release()


def test_the_longest_send_ends_inside_the_claim_margin():
    assert relay.LONGEST_SEND_SECONDS < relay.CLAIM_MARGIN.total_seconds()


def test_a_hung_broker_fails_a_send_within_the_claim_margin_and_drops_the_connection(silent_broker):
    outcome = {}

    def send():
        # The connection is per thread: this thread's points at the silent server.
        relay._broker.connection = relay.broker_connection(silent_broker)
        started = time.monotonic()
        try:
            relay.send_to_broker(OutboxEvent(type="relay_probe.relayed", envelope=ENVELOPE))
        except Exception as error:
            outcome["error"] = error
        outcome["seconds"] = time.monotonic() - started
        outcome["kept"] = getattr(relay._broker, "connection", None)

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    sender.join(30)

    assert not sender.is_alive(), "the send was still waiting on the broker after 30 s"
    assert isinstance(outcome.get("error"), BrokerError)
    assert outcome["seconds"] < relay.CLAIM_MARGIN.total_seconds()
    assert outcome["kept"] is None  # the next send connects afresh


# ── dispatch ────────────────────────────────────────────────────────────────


def test_an_event_goes_on_the_default_queue_unless_its_type_is_mapped(monkeypatch):
    monkeypatch.setitem(dispatch_module.QUEUE_BY_TYPE, "relay_probe.relayed", "projections")

    assert dispatch_module.queue_for("relay_probe.other") == "default"
    assert dispatch_module.queue_for("relay_probe.relayed") == "projections"


def test_a_type_mapped_to_an_unknown_queue_fails(monkeypatch):
    monkeypatch.setitem(dispatch_module.QUEUE_BY_TYPE, "relay_probe.relayed", "fast")

    with pytest.raises(ValueError, match="isn't a queue"):
        dispatch_module.queue_for("relay_probe.relayed")


def test_every_mapped_queue_is_a_queue():
    assert all(dispatch_module.queue_for(event_type) for event_type in dispatch_module.QUEUE_BY_TYPE)


def test_dispatch_is_an_idempotent_mu_task_named_as_the_relay_sends_it():
    task = dispatch_module.dispatch

    assert isinstance(task, MuTask)
    assert (task.name, task.queue, task.idempotent) == ("building_blocks.messaging.dispatch", "default", True)


def test_dispatch_counts_an_event_no_consumer_takes(caplog):
    with caplog.at_level(logging.DEBUG, logger=dispatch_module.logger.name):
        dispatch_module.dispatch.run(ENVELOPE)

    assert f"no consumer for relay_probe.relayed v1: event {ENVELOPE['id']}" in caplog.text


def test_dispatch_refuses_an_envelope_whose_type_it_cant_read():
    with pytest.raises(ValueError):
        dispatch_module.dispatch.run({**ENVELOPE, "type": "relay_probe.relayed"})


# ── the command ─────────────────────────────────────────────────────────────


class Passes:
    """A stand-in for relay_once: each call returns the next result (or raises it), then SIGTERM."""

    def __init__(self, *results):
        self.results, self.calls, self.stops, self.batches = list(results), 0, [], []

    def __call__(self, batch, *, stop):
        self.calls += 1
        self.batches.append(batch)
        self.stops.append(stop())
        result = self.results.pop(0)
        if not self.results:
            os.kill(os.getpid(), signal.SIGTERM)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture(autouse=True)
def refreshed(monkeypatch):
    """Each time the command drops broken or expired connections, before a pass."""
    calls = []
    monkeypatch.setattr(outbox_relay, "close_old_connections", lambda: calls.append(1))
    return calls


@pytest.fixture
def lag(monkeypatch):
    seen = []
    monkeypatch.setattr(relay, "outbox_lag_seconds", lambda: seen.append(1) or 12.0)
    return seen


@pytest.fixture
def waits(monkeypatch):
    """The command's waits, recorded instead of slept."""
    seen = []

    class Event(threading.Event):
        def wait(self, timeout=None):
            seen.append(timeout)
            return self.is_set()

    monkeypatch.setattr(outbox_relay, "threading", SimpleNamespace(Event=Event))
    return seen


def run(*args):
    out = StringIO()
    call_command("outbox_relay", *args, stdout=out)
    return out.getvalue()


def test_sigterm_stops_the_relay_cleanly_and_restores_the_signal_handlers(monkeypatch, lag, refreshed):
    passes = Passes(5, 3)
    monkeypatch.setattr(relay, "relay_once", passes)
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))

    assert run("--batch", "50") == "Outbox relay stopped.\n"

    assert passes.calls == len(refreshed) == 2
    assert passes.batches == [50, 50]
    assert passes.stops == [False, False]  # relay_once can ask whether to stop mid-pass
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == before


def test_the_stop_question_turns_true_once_sigterm_arrives(monkeypatch, lag):
    answers = []

    def one_pass(batch, *, stop):
        answers.append(stop())
        os.kill(os.getpid(), signal.SIGTERM)
        answers.append(stop())
        return 1

    monkeypatch.setattr(relay, "relay_once", one_pass)

    run()

    assert answers == [False, True]


def test_an_idle_relay_waits_between_passes(monkeypatch, lag, waits):
    passes = Passes(0, 0, 0)
    monkeypatch.setattr(relay, "relay_once", passes)

    run("--idle-seconds", "0.25")

    assert passes.calls == 3
    assert waits == [0.25, 0.25, 0.25]


def test_a_busy_relay_starts_the_next_pass_at_once(monkeypatch, lag, waits):
    passes = Passes(200, 200, 7)
    monkeypatch.setattr(relay, "relay_once", passes)

    run()

    assert passes.calls == 3 and waits == []


def test_a_failed_pass_is_logged_and_the_relay_backs_off_and_carries_on(monkeypatch, lag, waits, caplog):
    passes = Passes(OperationalError(2006, "MySQL server has gone away"), OperationalError(2006, "again"), 0)
    monkeypatch.setattr(relay, "relay_once", passes)
    monkeypatch.setattr(outbox_relay, "backoff_seconds", lambda failures: failures / 100)

    with caplog.at_level(logging.ERROR, logger=outbox_relay.logger.name):
        run()

    assert passes.calls == 3
    assert waits == [0.01, 0.02, 1.0]  # backoff grows; after a good pass, the idle wait
    assert "outbox relay pass failed (1 in a row); next pass in 0.0 s" in caplog.text
    assert "outbox relay pass failed (2 in a row)" in caplog.text


def test_a_good_pass_resets_the_backoff(monkeypatch, lag, waits):
    error = OperationalError(2006, "MySQL server has gone away")
    passes = Passes(error, 5, error, 0)
    monkeypatch.setattr(relay, "relay_once", passes)
    monkeypatch.setattr(outbox_relay, "backoff_seconds", lambda failures: failures / 100)

    run()

    assert waits == [0.01, 0.01, 1.0]  # the second failure is the first in a row again


@pytest.mark.parametrize("failures", [1025, 5000, 10**6])
def test_the_backoff_survives_a_long_outage(failures):
    assert 15.0 <= outbox_relay.backoff_seconds(failures) <= 30.0


@pytest.mark.parametrize("failures", range(1, 12))
def test_the_backoff_doubles_to_30_seconds_with_jitter(failures):
    cap = min(30.0, 2 ** (failures - 1))

    waits = [outbox_relay.backoff_seconds(failures) for _ in range(50)]

    assert all(cap / 2 <= wait <= cap for wait in waits)


def test_the_lag_is_logged_on_the_first_pass_and_then_once_a_minute(monkeypatch, lag):
    # Read at the start, then after each pass, and again to set the next time after a log.
    seconds = iter([0.0, 0.0, 0.0, 30.0, 59.0, 61.0, 61.0])
    monkeypatch.setattr(outbox_relay, "time", SimpleNamespace(monotonic=lambda: next(seconds)))
    monkeypatch.setattr(relay, "relay_once", Passes(1, 1, 1, 1))

    run()

    # The pass at 0 s logs (the next is due at 60 s); those at 30 and 59 s don't; the one at 61 s does.
    assert len(lag) == 2


@pytest.mark.parametrize(
    ("lag_seconds", "level"), [(12.0, logging.INFO), (299.0, logging.INFO), (300.0, logging.WARNING)]
)
def test_the_lag_is_a_warning_from_five_minutes(monkeypatch, caplog, lag_seconds, level):
    monkeypatch.setattr(relay, "outbox_lag_seconds", lambda: lag_seconds)

    with caplog.at_level(logging.INFO, logger=outbox_relay.logger.name):
        assert outbox_relay.record_lag() == lag_seconds

    (record,) = [record for record in caplog.records if record.getMessage().startswith("outbox lag")]
    assert record.levelno == level
    assert (record.metric, record.value) == ("outbox.lag_seconds", lag_seconds)


@pytest.mark.parametrize(
    ("args", "message"),
    [(["--batch", "0"], "--batch is at least 1"), (["--idle-seconds", "0"], "--idle-seconds is more than 0")],
)
def test_the_command_refuses_bad_options(args, message):
    with pytest.raises(CommandError, match=message):
        run(*args)
