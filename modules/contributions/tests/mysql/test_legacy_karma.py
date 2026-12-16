"""record_legacy_awards and remove_legacy_awards against the MySQL schema (issue 0095).

utils/karma.py's add_karma and remove_karma call them: tests/characterization/test_utils_karma.py
pins the helpers themselves, with the flag off and on. The flag store is an in-memory cache here.
"""

import uuid

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks import flags
from building_blocks.authz.core import Principal, load_grants
from building_blocks.cache import state
from modules.contributions import public
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow
from modules.contributions.flags import LEDGER_WRITES
from modules.contributions.policies import ADMINS
from modules.contributions.tests.mysql.support import a_row, a_task_with_groups, a_wallet, an_entry
from modules.contributions.tests.services.support import a_user, balance, entries, events, holding

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

LOCAL = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"legacy-karma-{alias}"}
    for alias in ("default", "state")
}
MESSAGE = "1187423351283728434"


@pytest.fixture(autouse=True)
def flag_store(settings):
    settings.CACHES = LOCAL
    state.delete(flags.SNAPSHOT_KEY)


def ledger_writes(percent):
    flags.set_flag(LEDGER_WRITES, percent, reason="issue 0095 test", actor=settings.SYSTEM_ADMIN_ID)
    # set_flag forgets the 30 s snapshot when its transaction commits, and a test's never does.
    state.delete(flags.SNAPSHOT_KEY)


@pytest.fixture
def world():
    return a_task_with_groups()


def new_row(user_id, task_id, karma=30, **values):
    """A row as add_karma writes it: approved, unclassified (source NULL), no message id."""
    return a_row(user_id, task_id, karma=karma, status=None, source=None, approved=True, **values)


def marks(row_id):
    row = KarmaActivityLogRow.objects.get(id=row_id)
    return (row.source, row.source_ref, row.status, row.award_generation)


def awarded_entry(user_id):
    [entry] = entries(user_id)
    return entry


# record_legacy_awards


def test_the_flag_is_declared_off():
    flag = flags.declared()[LEDGER_WRITES]
    assert (flag.kind, flag.owner, flag.default, flag.expires.isoformat()) == (
        "release",
        "contributions",
        False,
        "2027-06-30",
    )
    assert not flags.is_on(LEDGER_WRITES, user_id=a_user())


def test_with_the_flag_off_a_new_row_is_marked_and_nothing_else_changes(world):
    learner = a_wallet(karma=100)
    row = new_row(learner, world["task"])

    assert public.record_legacy_awards([row.id], reason="Meeting") == frozenset()

    assert marks(row.id) == ("legacy", f"kal:{row.id}", "approved", 1)
    assert entries(learner) == []
    assert balance(learner) == 100


def test_with_the_flag_on_a_new_row_is_awarded_through_the_ledger(world):
    ledger_writes(100)
    learner = a_wallet(karma=100)
    row = new_row(learner, world["task"])

    assert public.record_legacy_awards([row.id], reason=" Meeting ") == {row.id}

    assert marks(row.id) == ("legacy", f"kal:{row.id}", "approved", 1)
    entry = awarded_entry(learner)
    assert (
        entry.entry_type,
        entry.amount,
        entry.source,
        entry.source_ref,
        entry.submission_id,
        entry.org_id,
        entry.ig_id,
        entry.reason,
        entry.created_by,
    ) == ("award", 30, "legacy", f"kal:{row.id}", row.id, world["org"], world["ig"], "Meeting", None)
    assert balance(learner) == 130
    [(event_type, envelope)] = events(f"karma_entry:{entry.entry_uuid}")
    assert event_type == "contributions.karma_awarded"
    data = envelope["data"]
    assert (data["org_id"], data["ig_id"], data["submission_id"]) == (world["org"], world["ig"], row.id)


def test_with_the_flag_off_no_wallet_is_locked(world):
    learner = a_wallet()
    row = new_row(learner, world["task"])

    with CaptureQueriesContext(connection) as queries:
        public.record_legacy_awards([row.id])

    assert not [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"] and "`wallet`" in q["sql"]]


def test_with_the_flag_on_every_wallet_of_the_call_is_locked_in_user_order_before_the_ledger(world):
    ledger_writes(100)
    users = sorted(a_wallet() for _ in range(3))
    walletless = a_user()
    rows = [new_row(user, world["task"]) for user in [*users[::-1], walletless]]

    with CaptureQueriesContext(connection) as queries:
        public.record_legacy_awards([row.id for row in rows])

    sql = [q["sql"] for q in queries.captured_queries]
    locks = [i for i, text in enumerate(sql) if "FOR UPDATE" in text and "FROM `wallet`" in text]
    ledger = [i for i, text in enumerate(sql) if "karma_ledger_entry" in text]
    assert locks and ledger and locks[0] < ledger[0]
    assert "ORDER BY `wallet`.`user_id`" in sql[locks[0]]


def test_an_award_the_backfill_wrote_first_is_the_same_award(world):
    # The classifier and the backfill can take a row add_karma committed before marking it.
    ledger_writes(100)
    learner = a_wallet(karma=30)
    row = a_row(learner, world["task"], karma=30, status="approved", generation=1)
    an_entry(learner, amount=30, source="legacy", source_ref=f"kal:{row.id}", submission_id=row.id)

    assert public.record_legacy_awards([row.id]) == {row.id}

    assert len(entries(learner)) == 1
    assert balance(learner) == 30


def test_an_admin_s_reversal_puts_the_row_in_step(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id])

    public.reverse_award(principal=holding(ADMINS), entry_id=awarded_entry(learner).entry_uuid, reason="Wrong meeting")

    stored = KarmaActivityLogRow.objects.get(id=row.id)
    assert (stored.status, stored.karma, stored.appraiser_approved) == ("reversed", 0, None)
    assert balance(learner) == 0


def test_a_partial_rollout_awards_only_the_users_it_covers(world):
    ledger_writes(50)
    users = [a_wallet() for _ in range(40)]
    inside = next(user for user in users if flags.bucket(LEDGER_WRITES, user) < 50)
    outside = next(user for user in users if flags.bucket(LEDGER_WRITES, user) >= 50)
    rows = [new_row(inside, world["task"]), new_row(outside, world["task"])]

    assert public.record_legacy_awards([row.id for row in rows]) == {rows[0].id}

    assert [len(entries(inside)), len(entries(outside))] == [1, 0]
    assert [balance(inside), balance(outside)] == [30, 0]
    assert [marks(row.id)[0] for row in rows] == ["legacy", "legacy"]


def test_an_approval_of_no_karma_and_a_negative_row_get_no_award(world):
    ledger_writes(100)
    learner = a_wallet(karma=10)
    nothing = new_row(learner, world["task"], karma=0)
    negative = new_row(learner, world["task"], karma=-5)

    assert public.record_legacy_awards([nothing.id, negative.id]) == frozenset()

    assert marks(nothing.id) == ("legacy", f"kal:{nothing.id}", "approved", 1)
    assert marks(negative.id) == ("legacy", f"kal:{negative.id}", "rejected", 0)
    assert entries(learner) == []
    assert balance(learner) == 10


def test_a_user_without_a_wallet_is_left_to_the_legacy_path(world):
    ledger_writes(100)
    walletless = a_user()
    row = new_row(walletless, world["task"])

    assert public.record_legacy_awards([row.id]) == frozenset()

    assert marks(row.id) == ("legacy", f"kal:{row.id}", "approved", 1)
    assert not LedgerEntryRow.objects.filter(user_id=walletless).exists()


def test_the_award_goes_to_the_wallet_s_spelling_of_the_user_id(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner.upper(), world["task"])

    assert public.record_legacy_awards([row.id]) == {row.id}

    assert awarded_entry(learner).user_id == learner
    assert balance(learner) == 30


def test_a_row_the_classifier_marked_first_keeps_its_marks_and_is_awarded(world):
    ledger_writes(100)
    learner = a_wallet()
    row = a_row(learner, world["task"], karma=30, status="approved", generation=1)

    assert public.record_legacy_awards([row.id]) == {row.id}

    assert marks(row.id) == ("legacy", f"kal:{row.id}", "approved", 1)
    assert awarded_entry(learner).source_ref == f"kal:{row.id}"


def test_a_bot_row_is_marked_with_its_message_key_and_left_to_the_legacy_path(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])
    KarmaActivityLogRow.objects.filter(id=row.id).update(task_message_id=MESSAGE)

    assert public.record_legacy_awards([row.id]) == frozenset()

    assert marks(row.id) == ("discord", f"discord:{MESSAGE}:{world['task']}", "approved", 1)
    assert entries(learner) == []


def test_recording_the_same_row_again_awards_it_once(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])

    public.record_legacy_awards([row.id])
    assert public.record_legacy_awards([row.id]) == {row.id}

    assert len(entries(learner)) == 1
    assert balance(learner) == 30


def test_a_row_that_is_gone_is_skipped(world):
    ledger_writes(100)
    assert public.record_legacy_awards([str(uuid.uuid4())]) == frozenset()


@pytest.mark.parametrize(("title", "reason"), [("   ", None), (None, None), ("x" * 300, "x" * 255)])
def test_the_task_title_becomes_a_reason_that_fits(world, title, reason):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])

    public.record_legacy_awards([row.id], reason=title)

    assert awarded_entry(learner).reason == reason


# remove_legacy_awards


def test_removal_reverses_the_award_the_ledger_holds(world):
    ledger_writes(100)
    learner, remover = a_wallet(karma=100), a_user()
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id], reason="Meeting")
    award = awarded_entry(learner)
    with connection.cursor() as cursor:  # an award from an earlier month: its reversal is in that month
        cursor.execute("UPDATE karma_ledger_entry SET period = '2025-01' WHERE id = %s", [award.id])
    KarmaActivityLogRow.objects.filter(id=row.id).delete()  # remove_karma deletes the row first

    assert public.remove_legacy_awards([(learner, row.id)], removed_by=remover, reason="Meeting") == {row.id}

    [_, reversal] = entries(learner)
    assert (
        reversal.entry_type,
        reversal.amount,
        reversal.source,
        reversal.source_ref,
        reversal.reverses_entry_id,
        reversal.submission_id,
        reversal.org_id,
        reversal.ig_id,
        reversal.period,
        reversal.reason,
        reversal.created_by,
    ) == (
        "reversal",
        -30,
        "reversal",
        f"reversal:{award.id}",
        award.id,
        row.id,
        world["org"],
        world["ig"],
        "2025-01",
        "Meeting",
        remover,
    )
    assert balance(learner) == 100
    [(event_type, envelope)] = events(f"karma_entry:{reversal.entry_uuid}")
    assert event_type == "contributions.karma_reversed"
    assert envelope["data"]["reversed_entry_id"] == award.entry_uuid


def test_removal_reverses_even_with_the_flag_off(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id])
    ledger_writes(0)

    assert public.remove_legacy_awards([(learner, row.id)]) == {row.id}

    assert [entry.entry_type for entry in entries(learner)] == ["award", "reversal"]
    assert balance(learner) == 0


def test_removal_reverses_a_backfilled_award_that_names_the_row(world):
    learner = a_wallet(karma=30)
    row = a_row(learner, world["task"], karma=30, status="approved", generation=1)
    an_entry(learner, amount=30, source="legacy", source_ref=f"kal:{row.id}", submission_id=row.id)

    assert public.remove_legacy_awards([(learner, row.id)]) == {row.id}

    assert [(e.entry_type, e.amount, e.submission_id) for e in entries(learner)] == [
        ("award", 30, row.id),
        ("reversal", -30, row.id),
    ]
    assert balance(learner) == 0


def test_removal_reverses_a_bot_row_s_award_by_its_submission(world):
    learner = a_wallet(karma=30)
    ref = f"discord:{MESSAGE}:{world['task']}"
    row = a_row(learner, world["task"], karma=30, status="approved", generation=1, source="discord", ref=ref)
    an_entry(learner, amount=30, source="discord", source_ref=ref, submission_id=row.id)

    assert public.remove_legacy_awards([(learner, row.id.upper())]) == {row.id.upper()}

    assert [e.entry_type for e in entries(learner)] == ["award", "reversal"]
    assert balance(learner) == 0


def test_an_award_an_admin_reversed_is_handled_and_moves_nothing_more(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id])
    admin = holding(ADMINS)
    public.reverse_award(principal=admin, entry_id=awarded_entry(learner).entry_uuid, reason="Wrong meeting")

    assert public.remove_legacy_awards([(learner, row.id)]) == {row.id}

    assert [e.entry_type for e in entries(learner)] == ["award", "reversal"]
    assert balance(learner) == 0


def test_removing_twice_reverses_once(world):
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id])

    public.remove_legacy_awards([(learner, row.id)])
    assert public.remove_legacy_awards([(learner, row.id)]) == {row.id}

    assert [e.entry_type for e in entries(learner)] == ["award", "reversal"]
    assert balance(learner) == 0


def test_a_row_the_ledger_holds_no_award_for_is_left_to_the_legacy_debit(world):
    ledger_writes(100)
    learner = a_wallet(karma=30)
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id])
    other = new_row(learner, world["task"])  # its award was never recorded: the flag was off

    assert public.remove_legacy_awards([(learner, other.id)]) == frozenset()

    assert [e.entry_type for e in entries(learner)] == ["award"]


def test_a_row_id_that_makes_no_key_is_matched_by_its_submission_only(world):
    learner = a_wallet(karma=30)
    an_entry(learner, amount=30, source="legacy", source_ref="kal:held", submission_id="odd:id")

    assert public.remove_legacy_awards([(learner, "odd:id"), (learner, "no key here")]) == {"odd:id"}

    assert [e.entry_type for e in entries(learner)] == ["award", "reversal"]


def test_removal_locks_every_wallet_of_the_call_before_it_reads_the_ledger(world):
    users = sorted(a_wallet(karma=30) for _ in range(2))
    rows = [a_row(user, world["task"], karma=30, status="approved", generation=1) for user in users]
    an_entry(users[1], amount=30, source="legacy", source_ref=f"kal:{rows[1].id}", submission_id=rows[1].id)

    with CaptureQueriesContext(connection) as queries:
        assert public.remove_legacy_awards([(users[1], rows[1].id), (users[0], rows[0].id)]) == {rows[1].id}

    sql = [q["sql"] for q in queries.captured_queries]
    lock = next(i for i, text in enumerate(sql) if "FOR UPDATE" in text and "FROM `wallet`" in text)
    assert lock < next(i for i, text in enumerate(sql) if "karma_ledger_entry" in text)
    assert "ORDER BY `wallet`.`user_id`" in sql[lock] and all(user in sql[lock] for user in users)


def test_removing_nothing_reads_nothing():
    with CaptureQueriesContext(connection) as queries:
        assert public.remove_legacy_awards([]) == frozenset()
    assert [q["sql"] for q in queries.captured_queries if "karma_ledger_entry" in q["sql"]] == []


def test_a_principal_is_not_needed_to_remove(world):
    # remove_karma's callers are a member withdrawing their own report and the circle's lead:
    # neither holds contributions.reverse, so the removal is a system reversal.
    ledger_writes(100)
    learner = a_wallet()
    row = new_row(learner, world["task"])
    public.record_legacy_awards([row.id])
    member = Principal(learner, load_grants(learner))

    assert public.remove_legacy_awards([(learner, row.id)], removed_by=member.user_id) == {row.id}
    assert entries(learner)[-1].created_by == learner
