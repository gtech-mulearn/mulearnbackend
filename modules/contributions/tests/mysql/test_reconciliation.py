"""Karma reconciliation against the MySQL schema (issue 0100), with seeded drift.

A run reads every wallet, so these tests own the wallet and ledger tables: both are empty at rest.
"""

import datetime
import io
import json
import logging
import uuid

import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db.models import F

from building_blocks.models import ScheduleRun
from building_blocks.observability.logging import JsonFormatter
from building_blocks.scheduling import SLOT_HEADER
from modules.contributions import public
from modules.contributions.data.models import LedgerEntryRow, WalletRow
from modules.contributions.services import reconciliation
from modules.contributions.services.backfill import backfill_ledger
from modules.contributions.services.reconciliation import Drift, Reconciliation, check_user, run_reconciliation
from modules.contributions.tasks import reconcile_nightly
from modules.contributions.tests.mysql.support import a_row, a_task_with_groups, a_wallet, an_entry

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

LOGGER = "modules.contributions.services.reconciliation"
MINUTE = datetime.timedelta(minutes=1)


@pytest.fixture
def world():
    assert not WalletRow.objects.exists() and not LedgerEntryRow.objects.exists()
    return a_task_with_groups()


def move(user_id, karma):
    """What a legacy writer does: moves the wallet and writes no entry."""
    WalletRow.objects.filter(user_id=user_id).update(karma=F("karma") + karma)


def opened(user_id):
    return LedgerEntryRow.objects.get(user_id=user_id, entry_type="opening").created_at


def summary(caplog):
    [record] = [record for record in caplog.records if record.name == LOGGER and hasattr(record, "karma_drift_users")]
    return record


def test_no_drift_reports_nothing(world, caplog):
    learner = a_wallet(karma=120)
    a_row(learner, world["task"], karma=120, status="approved", generation=1)
    backfill_ledger(dry_run=False)
    public.award_direct(source="voucher", source_ref="voucher:probe-2", user_id=learner, amount=30)
    a_wallet()  # no opening yet, but 0 against 0: no drift
    a_wallet(karma=5)  # no opening yet, and nothing explains its karma: it drifts by 5

    with caplog.at_level(logging.INFO, logger=LOGGER):
        report = run_reconciliation()

    assert [(drift.wallet, drift.ledger) for drift in report.drifting] == [(5, 0)]
    caplog.clear()
    backfill_ledger(dry_run=False)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        report = run_reconciliation()

    assert (report.checked, report.drifting) == (3, [])
    record = summary(caplog)
    assert (record.levelno, record.karma_drift_users, record.users_checked, record.alert) == (
        logging.INFO,
        0,
        3,
        "ticket",
    )
    assert [r for r in caplog.records if hasattr(r, "drift_user_id")] == []


def test_seeded_drift_is_reported_with_its_users_amounts_and_sources(world, caplog):
    task = world["task"]
    day_before = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
    # Before the opening: an unclassified approval, held by the opening and never reported.
    learner = a_wallet(karma=99)
    a_row(learner, task, karma=99, status=None, source=None, approved=True, created_at=day_before)
    steady, ahead = a_wallet(karma=10), a_wallet()
    backfill_ledger(dry_run=False)
    later = opened(learner) + MINUTE
    # After it, writers move the learner's wallet without entries.
    a_row(learner, task, karma=30, status="approved", generation=1, updated_at=later)  # a legacy writer
    a_row(learner, task, karma=20, status=None, source=None, approved=True, updated_at=later)  # the bot, unclassified
    a_row(
        learner, task, karma=50, status="submitted", source="discord", ref=f"discord:1187423351283728434:{task}",
        approved=True, updated_at=later,
    )  # fmt: skip  # the bot decided it after it was classified
    a_row(
        learner,
        task,
        karma=0,
        status="approved",
        generation=1,
        source="app",
        ref=f"app:{uuid.uuid4()}",
        updated_at=later,
    )  # karma 0 moves nothing
    a_row(learner, task, karma=40, status="peer_approved", updated_at=later)  # waiting: moved nothing
    move(learner, 30 + 20 + 50 + 7)  # and 7 that no row explains
    # An entry appended without moving the wallet.
    an_entry(ahead, amount=40, source="voucher", source_ref="voucher:probe-3")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        report = run_reconciliation()

    assert sorted(report.drifting, key=lambda drift: drift.drift) == [
        Drift(ahead, 0, 40, {"unexplained": -40}),
        Drift(learner, 206, 99, {"legacy": 30, "unattributed": 20, "discord": 50, "unexplained": 7}),
    ]
    assert steady not in {drift.user_id for drift in report.drifting}
    record = summary(caplog)
    assert (record.levelno, record.karma_drift_users, record.users_checked) == (logging.WARNING, 2, 3)
    logged = {
        r.drift_user_id: (r.levelno, r.drift, r.drift_by_source) for r in caplog.records if hasattr(r, "drift_user_id")
    }
    assert logged == {
        learner: (logging.WARNING, 107, {"legacy": 30, "unattributed": 20, "discord": 50, "unexplained": 7}),
        ahead: (logging.WARNING, -40, {"unexplained": -40}),
    }
    # Both formats a deployment can choose show who drifts and why: LOG_FORMAT=text writes only the message.
    verbose = settings.LOGGING["formatters"]["verbose"]
    text = logging.Formatter(verbose["format"], style=verbose["style"])
    [line] = [r for r in caplog.records if getattr(r, "drift_user_id", None) == learner]
    assert text.format(line).endswith(
        f"WARNING karma drift: user {learner}, wallet 206, ledger 99, drift 107"
        " (discord 50, legacy 30, unattributed 20, unexplained 7)"
    )
    assert text.format(record).endswith("WARNING karma reconciliation: 2 of 3 users drift")
    fields = json.loads(JsonFormatter().format(line))
    assert (fields["drift_user_id"], fields["drift"], fields["drift_by_source"]) == (
        learner,
        107,
        {"legacy": 30, "unattributed": 20, "discord": 50, "unexplained": 7},
    )
    assert json.loads(JsonFormatter().format(record))["karma_drift_users"] == 2


def test_a_row_with_an_entry_is_no_drift(world):
    task = world["task"]
    learner = a_wallet()
    backfill_ledger(dry_run=False)
    later = opened(learner) + MINUTE
    # appraise names the submission; award_direct holds a legacy writer's row by its key.
    appraised = a_row(learner, task, karma=200, status="approved", generation=1, updated_at=later)
    an_entry(learner, amount=200, source="legacy", source_ref=f"kal:{appraised.id}#2", submission_id=appraised.id)
    written = a_row(learner, task, karma=25, status=None, source=None, approved=True, updated_at=later)
    an_entry(learner, amount=25, source="legacy", source_ref=f"kal:{written.id}")
    move(learner, 200 + 25 + 3)

    drift = check_user(learner)

    assert drift == Drift(learner, 228, 225, {"unexplained": 3})


def test_entries_under_another_spelling_of_the_user_id_count(world):
    learner = a_wallet(karma=50)
    backfill_ledger(dry_run=False)
    an_entry(learner.upper(), amount=50, source="voucher", source_ref="voucher:probe-4")  # user ids fold case
    move(learner, 50)

    assert (run_reconciliation().drifting, check_user(learner)) == ([], Drift(learner, 100, 100))


def test_batches_cover_every_wallet(world):
    users = sorted(a_wallet() for _ in range(3))
    move(users[1], 4)

    report = run_reconciliation(batch_size=2)

    assert (report.checked, report.batches, [drift.user_id for drift in report.drifting]) == (3, 2, [users[1]])


def test_the_command_checks_one_user_or_all(world):
    learner, steady = a_wallet(karma=9), a_wallet()
    backfill_ledger(dry_run=False)
    move(learner, 6)
    out = io.StringIO()

    call_command("contributions_reconcile", "--user", learner, stdout=out)

    assert out.getvalue() == f"{learner}: wallet 15, ledger 9, drift 6\n  unexplained               6\n"
    out = io.StringIO()
    call_command("contributions_reconcile", "--user", steady, stdout=out)
    assert out.getvalue() == f"{steady}: wallet 0, ledger 0, drift 0\nNo drift.\n"
    out = io.StringIO()
    call_command("contributions_reconcile", stdout=out)
    assert out.getvalue().splitlines()[:2] == [
        "Checked 2 wallets: 1 drift.",
        f"{learner}: wallet 15, ledger 9, drift 6",
    ]
    with pytest.raises(CommandError, match="has no wallet"):
        call_command("contributions_reconcile", "--user", str(uuid.uuid4()), stdout=io.StringIO())


@pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])
def test_the_nightly_job_runs_once_a_night_even_with_two_beats(monkeypatch):
    # Claims commit at once, so this test is transaction=True; it makes no rows but its claim.
    runs = []
    monkeypatch.setattr(reconciliation, "run_reconciliation", lambda: runs.append(1) or Reconciliation())
    night = datetime.datetime(2026, 12, 15, 21, 45, tzinfo=datetime.timezone.utc)  # 03:15 IST on the 16th
    headers = {SLOT_HEADER: night.isoformat()}
    try:
        first = reconcile_nightly.apply(task_id=str(uuid.uuid4()), headers=headers, throw=True).get()
        second = reconcile_nightly.apply(task_id=str(uuid.uuid4()), headers=headers, throw=True).get()
    finally:
        claims = list(ScheduleRun.objects.filter(schedule="contributions-reconcile-nightly").values_list("status"))
        ScheduleRun.objects.filter(schedule="contributions-reconcile-nightly", slot_start=night).delete()

    assert (first, second, runs, claims) == (0, None, [1], [("succeeded",)])
