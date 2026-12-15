"""Replaying dead letters on MySQL (issue 0063): replay_dead_letters, and what a replayed delivery does.

A delivery commits its work and inbox row, and its letter is resolved after that commit, as on a
worker, so these tests are transaction=True. dead_letter and inbox_record are unmanaged, so Django's
flush skips them: each test starts and ends without replay_probe rows. Sends run at once
(Task.apply), as a worker on the consumer's queue would; no broker.
"""

import logging
from dataclasses import dataclass
from io import StringIO

import pytest
from celery import current_app
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from kombu.exceptions import OperationalError as BrokerError

from building_blocks import clock
from building_blocks.management.commands import replay_dead_letters as command_module
from building_blocks.messaging import consumer as consumer_module
from building_blocks.messaging import registry
from building_blocks.messaging.consumer import ATTEMPTS, ConsumerTask, consumer, park
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.messaging.models import DeadLetter, InboxRecord
from building_blocks.messaging.registry import Subscription, subscribe

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

RECORD = "replay_probe.record"
EXTERNAL = "replay_probe.external"


@dataclass(frozen=True)
class Arrived(IntegrationEvent):
    EVENT_TYPE = "replay_probe.arrived"
    VERSION = 1
    PRODUCER = "replay_probe"


class Probe:
    def __init__(self):
        self.reset()

    def reset(self):
        self.calls, self.bug = [], None


probe = Probe()


@subscribe(Arrived)
@consumer(RECORD, queue="projections")
def record(envelope):
    probe.calls.append(envelope["id"])
    if probe.bug:
        raise RuntimeError(probe.bug)


@subscribe(Arrived)
@consumer(EXTERNAL, queue="integrations", external=True)
def external(envelope):
    probe.calls.append(envelope["id"])
    if probe.bug:
        raise ConnectionError(probe.bug)


def tables():
    InboxRecord.objects.filter(consumer__startswith="replay_probe.").delete()
    DeadLetter.objects.filter(consumer__startswith="replay_probe.").delete()


def at_once(task, args=None, kwargs=None, **options):
    return task.apply(args=args, kwargs=kwargs)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    probe.reset()
    tables()
    # The command first imports what a worker imports. These tests' consumers are registered above,
    # and the other modules' models aren't in available_apps, so that import is a no-op here;
    # test_replay_and_purge.py runs the real one in a fresh process.
    monkeypatch.setattr(current_app.loader, "import_default_modules", lambda: None)
    monkeypatch.setattr(consumer_module, "backoff", lambda retries: 0)
    monkeypatch.setattr(ConsumerTask, "apply_async", at_once)
    yield
    tables()


def event(n=1, type=None):
    envelope = Arrived(aggregate_type="probe", aggregate_id=f"r-{n}").to_envelope()
    return {**envelope, "type": type} if type else envelope


def parked(task=record, n=1):
    """Deliver an event to a consumer with a bug until it is parked; return the event and its letter."""
    probe.bug = "the first bug"
    envelope = event(n)
    assert task.apply(args=[envelope]).get() == "dead_letter"
    probe.reset()
    return envelope, DeadLetter.objects.get(consumer=task.consumer_name, event_id=envelope["id"])


def replay(*args):
    out = StringIO()
    call_command("replay_dead_letters", *args, stdout=out)
    return out.getvalue()


def is_open(letter):
    letter.refresh_from_db()
    return letter.resolved_at is None


def inbox(name):
    return list(InboxRecord.objects.filter(consumer=name).values_list("event_id", flat=True))


# ── replaying ───────────────────────────────────────────────────────────────


def test_a_replayed_dead_letter_runs_its_consumer_once_and_is_resolved():
    envelope, letter = parked()

    output = replay("--consumer", RECORD)

    assert probe.calls == [envelope["id"]]
    assert not is_open(letter)
    assert inbox(RECORD) == [envelope["id"]]
    assert output.splitlines() == [
        f"dead letter {letter.id}: {RECORD}, event {envelope['id']} ({envelope['type']}),"
        f" parked {letter.created_at:%Y-%m-%d %H:%M} UTC after {ATTEMPTS} attempts: sent",
        "Sent 1 of 1 open dead letters; 0 skipped, 0 not sent.",
        "Each is resolved once its consumer handles it; one that fails again stays open.",
    ]

    assert replay("--consumer", RECORD) == "No open dead letters to replay.\n"
    assert probe.calls == [envelope["id"]]


def test_a_letter_whose_event_was_handled_meanwhile_is_resolved_without_running_again():
    envelope, letter = parked()
    assert record.apply(args=[envelope]).get() == "handled"  # say, a redelivery after the fix
    assert is_open(letter)  # only a replay resolves letters: an ordinary delivery doesn't look
    probe.reset()

    replay("--id", str(letter.id))

    assert probe.calls == []
    assert not is_open(letter)


def test_one_replay_resolves_both_letters_of_a_delivery_parked_twice_at_once():
    envelope, letter = parked()
    # The spare two deliveries parking at the same moment can leave (consumer.park).
    spare = DeadLetter.objects.create(
        consumer=RECORD,
        event_id=envelope["id"],
        envelope=envelope,
        error="spare",
        attempts=ATTEMPTS,
        created_at=clock.now(),
    )

    assert "Sent 2 of 2 open dead letters" in replay("--consumer", RECORD)

    assert probe.calls == [envelope["id"]]  # the second send found the event in the inbox
    assert not is_open(letter) and not is_open(spare)


def test_a_replay_that_fails_again_leaves_its_letter_open_with_the_new_error(caplog):
    envelope, letter = parked()
    first_parked_at = letter.created_at
    probe.bug = "a second bug"

    with caplog.at_level(logging.ERROR, logger=consumer_module.logger.name):
        replay("--consumer", RECORD)

    assert is_open(letter)
    assert len(probe.calls) == ATTEMPTS
    assert "RuntimeError: a second bug" in letter.error and "the first bug" not in letter.error
    assert (letter.attempts, letter.created_at) == (ATTEMPTS, first_parked_at)
    assert DeadLetter.objects.filter(consumer=RECORD).count() == 1
    # The first park's alert, then the replay's, which says it was parked again.
    alerts = [line.getMessage() for line in caplog.records if getattr(line, "alert", None) == "dead_letter"]
    parked_line = f"dead letter: {RECORD} parked event {envelope['id']} ({envelope['type']}) after 8 attempts"
    assert alerts == [parked_line, parked_line + " again"]


def test_a_replay_resolves_only_its_own_consumers_letter_for_the_event():
    envelope, letter = parked()
    probe.bug = "the first bug"
    assert external.apply(args=[envelope]).get() == "dead_letter"
    other = DeadLetter.objects.get(consumer=EXTERNAL, event_id=envelope["id"])
    probe.reset()

    replay("--consumer", RECORD)

    assert not is_open(letter)
    assert is_open(other)


def test_a_letter_that_cant_be_resolved_at_once_is_resolved_by_the_retry(monkeypatch):
    envelope, letter = parked()
    resolve = consumer_module.resolve
    failures = []

    def resolve_failing_once(name, event_id):
        if not failures:
            failures.append(event_id)
            raise DatabaseError("the connection dropped")
        return resolve(name, event_id)

    monkeypatch.setattr(consumer_module, "resolve", resolve_failing_once)

    replay("--consumer", RECORD)

    assert probe.calls == [envelope["id"]]  # the retry found the event in the inbox
    assert not is_open(letter)


def test_an_external_consumers_letter_is_resolved_once_its_handler_succeeds():
    envelope, letter = parked(task=external)

    replay("--consumer", EXTERNAL)

    assert probe.calls == [envelope["id"]]
    assert inbox(EXTERNAL) == [envelope["id"]]
    assert not is_open(letter)


# ── letters a consumer can't take ───────────────────────────────────────────


def test_a_letter_for_a_version_its_consumer_doesnt_take_is_skipped_until_it_takes_it(monkeypatch):
    envelope = event(type="org.mulearn.replay_probe.arrived.v2")
    park(RECORD, envelope, error=f"{RECORD} takes replay_probe.arrived v1, not v2.", attempts=0)
    letter = DeadLetter.objects.get(consumer=RECORD)

    output = replay("--consumer", RECORD)

    assert f"after 0 attempts: skipped: {RECORD} takes replay_probe.arrived v1, not v2" in output
    assert "Sent 0 of 1 open dead letters; 1 skipped, 0 not sent." in output
    assert probe.calls == [] and is_open(letter)

    # The consumer is changed to take v2 and deployed.
    monkeypatch.setitem(
        registry._subscriptions["replay_probe.arrived"], RECORD, Subscription(RECORD, frozenset({1, 2}))
    )
    replay("--consumer", RECORD)

    assert probe.calls == [envelope["id"]]
    assert not is_open(letter)


def test_a_letter_whose_consumer_is_gone_or_no_longer_subscribes_is_skipped():
    park("replay_probe.renamed", event(1), error="boom", attempts=ATTEMPTS)
    park(RECORD, event(2, type="org.mulearn.replay_probe.departed.v1"), error="boom", attempts=ATTEMPTS)

    output = replay("--all")

    assert "skipped: there is no consumer called replay_probe.renamed" in output
    assert f"skipped: {RECORD} doesn't subscribe to replay_probe.departed" in output
    assert probe.calls == []
    assert DeadLetter.objects.filter(consumer__startswith="replay_probe.", resolved_at__isnull=True).count() == 2


# ── choosing letters ────────────────────────────────────────────────────────


def test_a_dry_run_lists_what_it_would_send_and_sends_nothing():
    envelope, letter = parked()

    output = replay("--consumer", RECORD, "--dry-run")

    assert output.splitlines()[0].endswith("attempts: would send")
    assert output.splitlines()[1:] == ["Would send 1 of 1 open dead letters; 0 skipped, 0 not sent."]
    assert probe.calls == [] and is_open(letter)


def test_letters_are_sent_oldest_first_and_id_chooses_one():
    first, first_letter = parked(n=1)
    second, second_letter = parked(n=2)

    assert replay("--consumer", RECORD, "--dry-run").index(f"dead letter {first_letter.id}:") == 0

    replay("--id", str(second_letter.id))

    assert probe.calls == [second["id"]]
    assert is_open(first_letter) and not is_open(second_letter)


def test_letters_are_read_a_batch_at_a_time_and_one_parked_meanwhile_waits(monkeypatch):
    monkeypatch.setattr(command_module, "BATCH", 2)
    letters = [parked(n=n) for n in range(1, 6)]
    queued, late = [], []

    def send(task, args=None, kwargs=None, **options):
        # On the broker, not yet run: as on a worker, each letter stays open while the command reads on.
        queued.append(args[0]["id"])
        if not late:  # parked while the command runs: after it started
            late.append(
                DeadLetter.objects.create(
                    consumer=RECORD, event_id="late", envelope=event(6), error="x", attempts=8, created_at=clock.now()
                )
            )

    monkeypatch.setattr(ConsumerTask, "apply_async", send)

    with CaptureQueriesContext(connection) as queries:
        output = replay("--consumer", RECORD)

    selects = [query["sql"] for query in queries if query["sql"].startswith("SELECT")]
    batches = [sql for sql in selects if "`dead_letter`" in sql and "LIMIT" in sql]
    assert len(batches) == 3 and all(sql.endswith("LIMIT 2") and "`error`" not in sql for sql in batches)
    assert "Sent 5 of 5 open dead letters; 0 skipped, 0 not sent." in output
    assert queued == [envelope["id"] for envelope, letter in letters]
    assert is_open(late[0])


def test_the_command_first_imports_the_modules_a_worker_imports(monkeypatch):
    """Consumers live in the modules' tasks.py, which a manage.py process hasn't imported."""
    envelope, letter = parked()
    consumers, subscriptions = dict(consumer_module._consumers), dict(registry._subscriptions)
    monkeypatch.setattr(consumer_module, "_consumers", {})
    monkeypatch.setattr(registry, "_subscriptions", {})

    def import_default_modules():  # what importing the modules' tasks.py does
        consumer_module._consumers.update(consumers)
        registry._subscriptions.update(subscriptions)

    monkeypatch.setattr(current_app.loader, "import_default_modules", import_default_modules)

    output = replay("--consumer", RECORD)

    assert "Sent 1 of 1 open dead letters; 0 skipped, 0 not sent." in output
    assert probe.calls == [envelope["id"]] and not is_open(letter)


def test_the_letters_must_be_chosen_and_exist():
    envelope, letter = parked()
    resolved_envelope, resolved = parked(n=2)
    DeadLetter.objects.filter(id=resolved.id).update(resolved_at=clock.now())

    for args, message in [
        ((), "Choose the letters"),
        (("--all", "--consumer", RECORD), "--all can't be combined"),
        (("--all", "--id", str(letter.id)), "--all can't be combined"),
        (("--id", "0"), "There is no dead letter 0"),
        (("--id", str(resolved.id)), f"Dead letter {resolved.id} was resolved at"),
        (("--id", str(letter.id), "--consumer", EXTERNAL), f"Dead letter {letter.id} is {RECORD}'s, not {EXTERNAL}'s"),
    ]:
        with pytest.raises(CommandError, match=message):
            replay(*args)

    assert probe.calls == [] and is_open(letter)


def test_a_letter_the_broker_refuses_stays_open_and_the_command_fails_after_sending_the_rest(monkeypatch):
    refused, refused_letter = parked(n=1)
    sent, sent_letter = parked(n=2)

    def send(task, args=None, kwargs=None, **options):
        if args[0]["id"] == refused["id"]:
            raise BrokerError("the broker is down")
        return at_once(task, args, kwargs)

    monkeypatch.setattr(ConsumerTask, "apply_async", send)
    out = StringIO()

    with pytest.raises(CommandError, match=f"The broker refused dead letters {refused_letter.id}. They stay open"):
        call_command("replay_dead_letters", "--consumer", RECORD, stdout=out)

    assert "attempts: not sent: OperationalError('the broker is down')" in out.getvalue()
    assert "Sent 1 of 2 open dead letters; 0 skipped, 1 not sent." in out.getvalue()
    assert probe.calls == [sent["id"]]
    assert is_open(refused_letter) and not is_open(sent_letter)
