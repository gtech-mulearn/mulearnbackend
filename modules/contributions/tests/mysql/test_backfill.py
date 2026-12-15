"""contributions_backfill against the MySQL schema (issue 0094): opening balances and the award backfill.

A run reads every wallet, so these tests own the wallet and ledger tables: both are empty at rest.
"""

import datetime
import io
import uuid
from collections import Counter

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks import clock
from building_blocks.messaging.models import OutboxEvent
from modules.contributions import public
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.services import backfill as service
from modules.contributions.services.backfill import OPENING_REASON, PAUSE_SECONDS, PENALTY_REASON, backfill_ledger
from modules.contributions.tests.services.support import a_user, audit, balance, entries, insert

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

UTC = datetime.timezone.utc
MESSAGE = "1187423351283728434"


@pytest.fixture
def world():
    """A task with an organization and an interest group."""
    assert not WalletRow.objects.exists() and not LedgerEntryRow.objects.exists()
    type_id, ig_id, org_id, task_id = (str(uuid.uuid4()) for _ in range(4))
    insert("task_type", id=type_id, title="Probe", **audit())
    insert("interest_group", id=ig_id, name=f"Probe {ig_id[:8]}", code=ig_id[:8], **audit())
    insert("organization", id=org_id, title="Probe College", code=org_id[:8], org_type="College", **audit())
    insert(
        "task_list",
        id=task_id,
        hashtag=f"#probe-{task_id[:8]}",
        title="t",
        type_id=type_id,
        karma=200,
        ig_id=ig_id,
        org_id=org_id,
        **audit(),
    )
    return {"task": task_id, "ig": ig_id, "org": org_id}


def a_wallet(karma=0):
    user_id = a_user()
    insert("wallet", id=str(uuid.uuid4()), user_id=user_id, karma=karma, karma_last_updated_at=clock.now(), **audit())
    return user_id


def at(*when):
    return datetime.datetime(*when, tzinfo=UTC)


def a_row(user_id, task_id, *, karma, status, generation=0, source="legacy", ref=None, created_at=None):
    """A karma_activity_log row as contributions_classify leaves it (source None: unclassified)."""
    row_id = str(uuid.uuid4())
    if source is not None and ref is None:
        ref = f"kal:{row_id}"
    created_at = created_at or clock.now()
    return KarmaActivityLogRow.objects.create(
        id=row_id,
        user_id=user_id,
        task_id=task_id,
        karma=karma,
        appraiser_approved=status in ("approved", "rejected") or None,
        source=source,
        source_ref=ref,
        status=status,
        award_generation=generation,
        created_by=user_id,
        created_at=created_at,
        updated_by=user_id,
        updated_at=created_at,
    )


def an_entry(user_id, *, amount, source, source_ref, submission_id=None, entry_type="award"):
    """An entry a command wrote before the backfill ran."""
    LedgerEntryRow(
        entry_uuid=str(uuid.uuid4()),
        user_id=user_id,
        submission_id=submission_id,
        entry_type=entry_type,
        amount=amount,
        source=source,
        source_ref=source_ref,
        period=clock.period_key(clock.now()),
        created_at=clock.now(),
    ).save()


def ledger(user_id):
    return [(e.entry_type, e.amount, e.source, e.source_ref, e.submission_id, e.period) for e in entries(user_id)]


def every_wallet_matches_its_ledger(*, but=()):
    for user_id, karma in WalletRow.objects.values_list("user_id", "karma"):
        if user_id not in but:
            assert karma == public.ledger_balance(user_id), f"wallet {user_id} differs from its ledger"


def test_each_user_s_ledger_adds_up_to_their_wallet(world):
    task = world["task"]
    # 200 + 50 - 5 from classified rows, and 30 the rows don't explain: an unclassified approval.
    learner = a_wallet(karma=275)
    march = at(2025, 3, 31, 19, 0)  # 00:30 on 1 April in IST
    discord = a_row(
        learner, task, karma=200, status="approved", generation=1, source="discord", ref=f"discord:{MESSAGE}:{task}",
        created_at=march,
    )  # fmt: skip
    legacy = a_row(learner, task, karma=50, status="approved", generation=1, created_at=at(2025, 6, 10))
    a_row(learner, task, karma=0, status="approved", generation=1, created_at=at(2025, 6, 11))  # no award
    a_row(learner, task, karma=0, status="peer_approved", created_at=at(2025, 6, 12))
    penalty = a_row(learner, task, karma=-5, status="rejected", created_at=at(2025, 7, 1))
    a_row(learner, task, karma=30, status=None, source=None, created_at=at(2025, 7, 2))
    empty, veteran = a_wallet(), a_wallet(karma=100)
    events = OutboxEvent.objects.count()

    report = backfill_ledger(dry_run=False)

    now = clock.period_key(clock.now())
    assert ledger(learner) == [
        ("award", 200, "discord", f"discord:{MESSAGE}:{task}", discord.id, "2025-04"),
        ("award", 50, "legacy", f"kal:{legacy.id}", legacy.id, "2025-06"),
        ("penalty", -5, "legacy", f"kal:{penalty.id}", penalty.id, "2025-07"),
        ("opening", 30, "opening", f"opening:{learner}", None, now),
    ]
    attributed = (world["org"], world["ig"])
    assert [(e.org_id, e.ig_id, e.reason, e.created_by) for e in entries(learner)] == [
        (*attributed, None, None),
        (*attributed, None, None),
        (*attributed, PENALTY_REASON, None),
        (None, None, OPENING_REASON, None),
    ]
    assert ledger(empty) == [("opening", 0, "opening", f"opening:{empty}", None, now)]
    assert ledger(veteran) == [("opening", 100, "opening", f"opening:{veteran}", None, now)]
    every_wallet_matches_its_ledger()
    # The entries describe karma already in the wallets: no balance moves and no event is published.
    assert [balance(learner), balance(empty), balance(veteran)] == [275, 0, 100]
    assert OutboxEvent.objects.count() == events
    assert (report.scanned, report.opened, report.held, report.finished) == (3, 3, {}, True)
    assert report.entries == Counter({"award": 2, "penalty": 1, "opening": 3})
    assert report.karma == Counter({"award": 250, "penalty": -5, "opening": 130})


def test_a_second_run_creates_no_entries(world):
    task = world["task"]
    learner = a_wallet(karma=80)
    a_row(learner, task, karma=80, status="approved", generation=1)
    a_wallet(karma=5)
    backfill_ledger(dry_run=False)
    before = list(LedgerEntryRow.objects.order_by("id").values_list("id", "entry_uuid", "amount"))
    # A row approved after the user's opening exists: drift is for adjust, never a second backfill.
    a_row(learner, task, karma=20, status="approved", generation=1)

    again = backfill_ledger(dry_run=False)

    assert list(LedgerEntryRow.objects.order_by("id").values_list("id", "entry_uuid", "amount")) == before
    assert (again.opened, again.already_opened, again.held, again.entries) == (0, 2, {}, Counter())


def test_the_dry_run_writes_nothing_and_reports_what_a_run_would_write(world):
    task = world["task"]
    learner = a_wallet(karma=60)
    a_row(learner, task, karma=50, status="approved", generation=1)
    a_row(learner, task, karma=-2, status="rejected")
    short = a_wallet(karma=1)
    a_row(short, task, karma=9, status="approved", generation=1)

    with CaptureQueriesContext(connection) as queries:
        dry = backfill_ledger()

    assert not LedgerEntryRow.objects.exists()
    assert not [query["sql"] for query in queries if "FOR UPDATE" in query["sql"] or "INSERT" in query["sql"]]
    real = backfill_ledger(dry_run=False)
    assert dry.dry_run and not real.dry_run
    assert (dry.opened, dry.entries, dry.karma, dry.held) == (real.opened, real.entries, real.karma, real.held)
    assert dry.held == {short: "Its opening entry would be -8: the wallet holds 1, and its entries would add up to 9."}


def test_a_user_whose_opening_would_be_negative_is_held_until_the_wallet_is_fixed(world):
    task = world["task"]
    short = a_wallet(karma=100)
    row = a_row(short, task, karma=150, status="approved", generation=1)
    negative = a_wallet(karma=-20)
    fine = a_wallet(karma=10)

    report = backfill_ledger(dry_run=False)

    assert report.held == {
        short: "Its opening entry would be -50: the wallet holds 100, and its entries would add up to 150.",
        negative: "Its opening entry would be -20: the wallet holds -20, and its entries would add up to 0.",
    }
    assert (entries(short), entries(negative), report.opened) == ([], [], 1)
    every_wallet_matches_its_ledger(but=(short, negative))
    # Someone corrects the wallet, and the backfill runs again for the user.
    WalletRow.objects.filter(user_id=short).update(karma=150)

    again = backfill_ledger(dry_run=False)

    assert set(again.held) == {negative}
    assert ledger(short) == [
        ("award", 150, "legacy", f"kal:{row.id}", row.id, clock.period_key(row.created_at)),
        ("opening", 0, "opening", f"opening:{short}", None, clock.period_key(clock.now())),
    ]
    assert (again.opened, again.already_opened, len(entries(fine))) == (1, 1, 1)


def test_entries_already_in_the_ledger_count_toward_the_opening(world):
    task = world["task"]
    learner = a_wallet(karma=210)
    # appraise approved this row through the ledger: its award entry exists, and the wallet has it.
    appraised = a_row(learner, task, karma=200, status="approved", generation=1)
    an_entry(learner, amount=200, source="legacy", source_ref=f"kal:{appraised.id}", submission_id=appraised.id)
    public.award_direct(source="voucher", source_ref="voucher:probe-1", user_id=learner, amount=40)

    report = backfill_ledger(dry_run=False)

    assert [(e.entry_type, e.amount) for e in entries(learner)] == [("award", 200), ("award", 40), ("opening", 10)]
    assert (report.already_in_ledger, report.entries) == (1, Counter({"opening": 1}))
    every_wallet_matches_its_ledger()


def test_a_row_whose_key_another_member_holds_holds_its_user(world):
    task = world["task"]
    learner, other = a_wallet(karma=50), a_wallet(karma=50)
    row = a_row(learner, task, karma=50, status="approved", generation=1)
    an_entry(other, amount=50, source="legacy", source_ref=f"kal:{row.id}")

    report = backfill_ledger(dry_run=False)

    assert report.held == {learner: f"Row {row.id}'s key legacy kal:{row.id} is held by another member's entry."}
    assert entries(learner) == []
    assert [(e.entry_type, e.amount) for e in entries(other)] == [("award", 50), ("opening", 0)]


def test_rows_and_entries_under_another_spelling_of_the_user_id_are_the_user_s(world):
    task = world["task"]
    learner = a_wallet(karma=300)
    loud = learner.upper()  # user ids fold case: the database takes it as the same user
    row = a_row(loud, task, karma=200, status="approved", generation=1)
    appraised = a_row(learner, task, karma=60, status="approved", generation=1)
    an_entry(loud, amount=60, source="legacy", source_ref=f"kal:{appraised.id}", submission_id=appraised.id)

    report = backfill_ledger(dry_run=False)

    assert report.held == {}
    written = LedgerEntryRow.objects.filter(user_id=learner).order_by("id")
    assert [(e.user_id, e.entry_type, e.amount, e.submission_id) for e in written] == [
        (loud, "award", 60, appraised.id),
        (learner, "award", 200, row.id),  # entries take the wallet's spelling
        (learner, "opening", 40, None),
    ]
    every_wallet_matches_its_ledger()


def test_an_entry_takes_its_task_s_groups_whatever_the_spelling_of_the_task_id(world):
    learner = a_wallet(karma=40)
    row = a_row(learner, world["task"].upper(), karma=40, status="approved", generation=1)  # task ids fold case

    backfill_ledger(dry_run=False)

    award = LedgerEntryRow.objects.get(submission_id=row.id)
    assert (award.amount, award.org_id, award.ig_id) == (40, world["org"], world["ig"])


def test_a_key_taken_while_it_runs_holds_the_user_and_writes_none_of_their_entries(world, monkeypatch):
    task = world["task"]
    learner, other = a_wallet(karma=70), a_wallet()
    row = a_row(learner, task, karma=50, status="approved", generation=1)
    an_entry(other, amount=50, source="legacy", source_ref=f"kal:{row.id}")
    WalletRow.objects.filter(user_id=other).update(karma=50)
    # The read misses the other member's entry, as if it were committed after the read.
    monkeypatch.setattr(service, "_holders", lambda user_id, keys: (set(), set()))

    report = backfill_ledger(dry_run=False)

    assert report.held == {
        learner: "A key this user's entries need was taken while the backfill ran: run it again.",
    }
    assert entries(learner) == []
    assert (report.opened, report.entries) == (1, Counter({"opening": 1}))  # the other member's


def test_a_wallet_deleted_after_its_batch_was_read_is_skipped(world):
    assert service._plan(str(uuid.uuid4()), lock=True) is service._Skipped.GONE


def test_batches_go_in_user_id_order_and_resume_after_a_user(world):
    users = sorted(a_wallet() for _ in range(3))
    done = []

    first = backfill_ledger(dry_run=False, batch_size=2, max_batches=1, progress=lambda report, n: done.append(n))

    assert (first.last_user_id, first.opened, first.finished, done) == (users[1], 2, False, [2])
    assert [bool(entries(user_id)) for user_id in users] == [True, True, False]
    rest = backfill_ledger(dry_run=False, batch_size=2, after_user_id=first.last_user_id)
    assert (rest.scanned, rest.opened, rest.finished) == (1, 1, True)


def test_it_stops_cleanly_when_the_server_stays_busy_after_three_pauses(world):
    a_wallet()
    naps = []

    report = backfill_ledger(dry_run=False, load=iter([26, 30, 40, 26]).__next__, sleep=naps.append)

    assert (report.busy, report.pauses, report.scanned, report.finished) == (True, 3, 0, False)
    assert naps == [PAUSE_SECONDS] * 3
    assert not LedgerEntryRow.objects.exists()


def test_it_goes_on_once_the_server_is_quiet_again(world):
    a_wallet()
    naps = []
    loads = iter([26, 25, 3])  # busy, then at the limit, which is quiet enough; then the next batch

    report = backfill_ledger(dry_run=False, batch_size=1, load=lambda: next(loads), sleep=naps.append)

    assert (report.busy, report.pauses, naps, report.opened, report.finished) == (False, 1, [PAUSE_SECONDS], 1, True)


def test_threads_running_is_read_from_the_server(world):
    assert service.threads_running() >= 1  # this statement, at least


def test_the_command_is_a_dry_run_by_default_and_lists_the_users_held(world):
    held, fine = a_wallet(karma=-3), a_wallet(karma=10)
    out = io.StringIO()

    call_command("contributions_backfill", stdout=out)

    text = out.getvalue()
    assert "Dry run: nothing was written. Run with --no-dry-run to write." in text
    assert "Would open: 1 users, with 1 entries" in text
    assert "  opening         1 entries           10 karma" in text
    assert f"Held for review: 1 users\n  {held}: Its opening entry would be -3" in text
    assert not LedgerEntryRow.objects.exists()

    out = io.StringIO()
    call_command("contributions_backfill", "--no-dry-run", stdout=out)

    assert "Opened: 1 users, with 1 entries" in out.getvalue()
    assert ledger(fine) == [("opening", 10, "opening", f"opening:{fine}", None, clock.period_key(clock.now()))]


def test_the_command_says_where_to_resume_after_a_busy_stop(world, monkeypatch):
    users = sorted(a_wallet() for _ in range(2))
    loads = iter([1, 99, 99, 99, 99])  # quiet for the first batch, then busy
    monkeypatch.setattr(service, "threads_running", lambda: next(loads))
    monkeypatch.setattr(service, "PAUSE_SECONDS", 0)
    out = io.StringIO()

    call_command("contributions_backfill", "--no-dry-run", "--batch", "1", stdout=out)

    assert (
        f"Stopped: Threads_running stayed above 25 after 3 pauses. Resume with --after-user-id {users[0]}"
        in out.getvalue()
    )
    assert "Paused 3 times for a busy server." in out.getvalue()


@pytest.mark.parametrize("argument", [["--batch", "0"], ["--batch", "5001"], ["--max-threads-running", "0"]])
def test_the_command_refuses_out_of_range_numbers(world, argument):
    with pytest.raises(CommandError):
        call_command("contributions_backfill", *argument, stdout=io.StringIO())
