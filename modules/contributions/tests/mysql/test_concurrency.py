"""The ledger commands under real concurrency, on MySQL (issue 0088).

Each test runs two commands in two threads, each with its own connection, and runs 20 times. A
barrier inside the commands proves the race is real: it opens only once both threads are inside
their command's transaction, before either takes its first row lock (or, for record_submission,
after both have read). A thread that never arrives breaks the barrier after WAIT seconds and fails
the test instead of hanging it.

Rows must be committed to be seen across connections, so these tests are transaction=True. Django's
flush covers managed tables only and every table here is unmanaged, so each test deletes the rows it
made. Every test ends by checking that each wallet it made equals the sum of its ledger entries.
"""

import itertools
import random
import threading
import time
import uuid

import pytest
from django.db import connection, connections

from modules.contributions import public
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow
from modules.contributions.domain.errors import EntryNotFound, SourceRefTaken, StaleGeneration
from modules.contributions.policies import ADMINS, APPRAISER
from modules.contributions.services import backfill, commands
from modules.contributions.tests.services.support import a_member, audit, balance, holding, insert

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

RUNS = range(20)
WAIT = 10  # seconds a thread waits for the other before the test fails


class World:
    """The rows one test makes, so it can delete them: transaction=True rolls nothing back."""

    def __init__(self):
        self.users, self.wallets, self.tasks = [], [], []
        self.type_id = str(uuid.uuid4())
        self.ig_id = str(uuid.uuid4())
        insert("task_type", id=self.type_id, title="Probe", **audit())
        insert("interest_group", id=self.ig_id, name=f"Probe {self.ig_id[:8]}", code=self.ig_id[:8], **audit())
        self.task = self.a_task()

    def a_task(self):
        task_id = str(uuid.uuid4())
        insert(
            "task_list",
            id=task_id,
            hashtag=f"#probe-{task_id[:8]}",
            title="t",
            type_id=self.type_id,
            karma=200,
            ig_id=self.ig_id,
            **audit(),
        )
        self.tasks.append(task_id)
        return task_id

    def principal(self, role=None, *, wallet=False):
        principal = holding(role) if role else a_member()
        self.users.append(principal.user_id)
        if wallet:
            insert("wallet", id=str(uuid.uuid4()), user_id=principal.user_id, karma=0, **audit_wallet())
            self.wallets.append(principal.user_id)
        return principal

    def submission(self, learner):
        ref = f"app:{uuid.uuid4()}"
        return public.record_submission(
            principal=learner, task_id=self.task, source="app", source_ref=ref
        ).submission_id

    def check_and_delete(self):
        try:
            for user_id in self.wallets:
                assert balance(user_id) == public.ledger_balance(user_id), f"wallet {user_id} drifted from its ledger"
        finally:
            self.delete()

    def delete(self):
        users = self.users or [""]
        marks = ", ".join(["%s"] * len(users))
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT id FROM karma_activity_log WHERE user_id IN ({marks})", users)
            subjects = [f"submission:{row_id}" for (row_id,) in cursor.fetchall()]
            cursor.execute(f"SELECT entry_uuid FROM karma_ledger_entry WHERE user_id IN ({marks})", users)
            subjects += [f"karma_entry:{entry_id}" for (entry_id,) in cursor.fetchall()]
            if subjects:
                cursor.execute(
                    f"DELETE FROM outbox_event WHERE subject IN ({', '.join(['%s'] * len(subjects))})", subjects
                )
            for table in ("karma_ledger_entry", "karma_activity_log", "wallet", "user_role_link"):
                cursor.execute(f"DELETE FROM `{table}` WHERE user_id IN ({marks})", users)
            cursor.execute(f"DELETE FROM `user` WHERE id IN ({marks})", users)
            tasks = self.tasks or [""]
            cursor.execute(f"DELETE FROM task_list WHERE id IN ({', '.join(['%s'] * len(tasks))})", tasks)
            cursor.execute("DELETE FROM task_type WHERE id = %s", [self.type_id])
            cursor.execute("DELETE FROM interest_group WHERE id = %s", [self.ig_id])


def audit_wallet():
    values = audit()
    return {"karma_last_updated_at": values["created_at"], **values}


@pytest.fixture
def world():
    made = World()
    yield made
    made.check_and_delete()


def race(*calls):
    """Run each call in a thread of its own, with a connection of its own. Returns, in call order,
    each call's result or the exception it raised."""
    outcomes = [None] * len(calls)

    def run(index, call):
        try:
            outcomes[index] = call()
        except Exception as error:  # each test asserts on the exception it expects
            outcomes[index] = error
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(index, call)) for index, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a thread never finished"
    return outcomes


def meet_inside(monkeypatch, *names):
    """Make the first call of each thread to commands.<name> wait there for the other thread.

    Each name is a step a command takes inside its transaction before its first row lock, so the
    barrier opens only with both threads inside their commands at once. A deadlock retry runs the
    body again; it doesn't wait twice."""
    barrier = threading.Barrier(2, timeout=WAIT)
    arrivals = itertools.count()
    for name in names:
        real = getattr(commands, name)

        def waiting(*args, _real=real, **kwargs):
            if next(arrivals) < 2:
                barrier.wait()
            return _real(*args, **kwargs)

        monkeypatch.setattr(commands, name, waiting)
    return barrier


def met(barrier):
    """Both threads reached the barrier and it opened: the commands really overlapped."""
    return not barrier.broken and barrier.n_waiting == 0


def approval(appraiser, submission_id, generation=1):
    return lambda: public.appraise(
        principal=appraiser, submission_id=submission_id, expected_generation=generation, decision="approve"
    )


@pytest.mark.parametrize("run", RUNS)
def test_two_appraisers_approving_at_once_make_one_award(world, monkeypatch, run):
    learner = world.principal(wallet=True)
    submission_id = world.submission(learner)
    first, second = world.principal(APPRAISER), world.principal(APPRAISER)
    barrier = meet_inside(monkeypatch, "_locked_submission")

    outcomes = race(approval(first, submission_id), approval(second, submission_id))

    assert met(barrier)
    assert sorted(outcome.created for outcome in outcomes) == [False, True], outcomes
    assert len({outcome.entry_id for outcome in outcomes}) == 1
    assert LedgerEntryRow.objects.filter(user_id=learner.user_id).count() == 1
    assert balance(learner.user_id) == 200


@pytest.mark.parametrize("run", RUNS)
def test_one_discord_message_recorded_twice_at_once_is_one_submission(world, monkeypatch, run):
    learner = world.principal()
    ref = f"discord:{random.randint(10**17, 10**18 - 1)}:{world.task}"
    # Both threads read "not recorded yet" before either inserts, so one insert must lose to the
    # UNIQUE key, and its locking read must find the winner's row.
    barrier = threading.Barrier(2, timeout=WAIT)
    arrivals = itertools.count()
    real = commands._recorded
    fallbacks = []

    def read_then_wait(source, source_ref, lock=False):
        found = real(source, source_ref, lock=lock)
        if lock:
            fallbacks.append(found)
        elif next(arrivals) < 2:
            barrier.wait()
        return found

    monkeypatch.setattr(commands, "_recorded", read_then_wait)

    def record():
        return public.record_submission(principal=learner, task_id=world.task, source="discord", source_ref=ref)

    outcomes = race(record, record)

    assert met(barrier)
    assert len(fallbacks) == 1 and fallbacks[0] is not None  # the loser's insert hit the key
    assert sorted(outcome.created for outcome in outcomes) == [False, True], outcomes
    assert len({outcome.submission_id for outcome in outcomes}) == 1
    assert KarmaActivityLogRow.objects.filter(source="discord", source_ref=ref).count() == 1


@pytest.mark.parametrize("run", RUNS)
def test_an_approval_and_a_reversal_at_once_leave_a_consistent_state(world, monkeypatch, run):
    learner = world.principal(wallet=True)
    appraiser, admin = world.principal(APPRAISER), world.principal(ADMINS)
    submission_id = world.submission(learner)
    award = approval(appraiser, submission_id)()
    barrier = meet_inside(monkeypatch, "_reason", "_locked_submission")  # reverse_award, appraise

    reversal, again = race(
        lambda: public.reverse_award(principal=admin, entry_id=award.entry_id, reason="Awarded twice"),
        approval(appraiser, submission_id, generation=2),
    )

    assert met(barrier)
    assert reversal.amount == -200, reversal
    row = KarmaActivityLogRow.objects.get(id=submission_id)
    kinds = list(LedgerEntryRow.objects.filter(user_id=learner.user_id).order_by("id").values_list("entry_type"))
    if isinstance(again, StaleGeneration):  # the approval came first, while generation 1 was approved
        assert (row.status, row.award_generation, balance(learner.user_id)) == ("reversed", 1, 0)
        assert kinds == [("award",), ("reversal",)]
    else:  # the reversal came first: the approval awarded generation 2
        assert (again.created, again.award_generation) == (True, 2), again
        assert (row.status, row.award_generation, balance(learner.user_id)) == ("approved", 2, 200)
        assert kinds == [("award",), ("reversal",), ("award",)]


@pytest.mark.parametrize("run", RUNS)
def test_a_reversal_before_its_award_commits_finds_no_entry(world, monkeypatch, run):
    learner = world.principal(wallet=True)
    appraiser, admin = world.principal(APPRAISER), world.principal(ADMINS)
    submission_id = world.submission(learner)
    entry = {}
    inserted, tried = threading.Event(), threading.Event()
    real_uuid, real_move = commands.uuid7_str, commands._move_balance

    def remembered_uuid():
        return entry.setdefault("id", real_uuid())

    def move_after_the_reversal_tried(wallet, amount, now):
        # The award's entry is written but not committed: let the reversal try it now.
        inserted.set()
        assert tried.wait(WAIT), "the reversal never ran"
        return real_move(wallet, amount, now)

    monkeypatch.setattr(commands, "uuid7_str", remembered_uuid)
    monkeypatch.setattr(commands, "_move_balance", move_after_the_reversal_tried)

    def reverse_too_early():
        assert inserted.wait(WAIT), "the approval never wrote its entry"
        try:
            return public.reverse_award(principal=admin, entry_id=entry["id"], reason="Too early")
        finally:
            tried.set()

    awarded, refused = race(approval(appraiser, submission_id), reverse_too_early)

    assert isinstance(refused, EntryNotFound), refused
    assert (awarded.created, awarded.entry_id) == (True, entry["id"]), awarded
    assert list(LedgerEntryRow.objects.filter(user_id=learner.user_id).values_list("entry_type")) == [("award",)]
    assert balance(learner.user_id) == 200
    monkeypatch.undo()
    # Once committed, the award is there to reverse.
    assert public.reverse_award(principal=admin, entry_id=entry["id"], reason="Now").amount == -200


@pytest.mark.parametrize("run", RUNS)
def test_two_awards_to_one_member_at_once_both_count(world, monkeypatch, run):
    learner = world.principal(wallet=True)
    barrier = meet_inside(monkeypatch, "_locked_wallet")

    def award(key, amount):
        return lambda: public.award_direct(
            source="voucher", source_ref=f"voucher:{key}", user_id=learner.user_id, amount=amount
        )

    outcomes = race(award(uuid.uuid4(), 10), award(uuid.uuid4(), 25))

    assert met(barrier)
    assert [outcome.created for outcome in outcomes] == [True, True], outcomes
    assert balance(learner.user_id) == 35


@pytest.mark.parametrize("run", RUNS)
def test_one_system_award_key_for_two_members_at_once_is_one_award(world, monkeypatch, run):
    first, second = world.principal(wallet=True), world.principal(wallet=True)
    key = f"voucher:{uuid.uuid4()}"
    # Both threads read "no entry holds the key", each under its own wallet's lock, before either
    # inserts: one insert then loses to the UNIQUE key, and its fallback read finds the winner's.
    barrier = threading.Barrier(2, timeout=WAIT)
    reads = itertools.count()
    real = commands._held

    def read_then_wait(source, source_ref):
        found = real(source, source_ref)
        if next(reads) < 2:
            barrier.wait()
        return found

    monkeypatch.setattr(commands, "_held", read_then_wait)

    def award(member):
        return lambda: public.award_direct(source="voucher", source_ref=key, user_id=member.user_id, amount=10)

    outcomes = race(award(first), award(second))

    assert met(barrier)
    # A third read: the loser's fallback after its insert hit the key, or a deadlock retry's.
    assert next(reads) >= 3
    created = [outcome for outcome in outcomes if not isinstance(outcome, Exception)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, Exception)]
    assert len(created) == 1 and created[0].created, outcomes
    assert len(refused) == 1 and isinstance(refused[0], SourceRefTaken), outcomes
    assert LedgerEntryRow.objects.filter(source="voucher", source_ref=key).count() == 1
    assert balance(first.user_id) + balance(second.user_id) == 10


def lock_waits():
    """How many lock requests wait now. information_schema.INNODB_TRX can miss a SELECT ... FOR UPDATE
    that waits while the optimizer reads a unique key's row; performance_schema shows it."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM performance_schema.data_lock_waits")
        return cursor.fetchone()[0]


@pytest.mark.parametrize("run", RUNS)
def test_an_award_during_its_member_s_backfill_waits_for_it(world, monkeypatch, run):
    # The backfill locks the wallet before it reads the user's rows and ledger, so an award that
    # comes in between waits and lands after the opening: the ledger still adds up to the wallet.
    learner = world.principal(wallet=True)
    with connection.cursor() as cursor:
        cursor.execute("UPDATE wallet SET karma = 100 WHERE user_id = %s", [learner.user_id])
    holding, awarded = threading.Event(), threading.Event()
    blocked = []
    real = backfill._rows

    def rows_once_the_award_waits(user_id):
        holding.set()
        deadline = time.monotonic() + WAIT
        while not (awarded.is_set() or lock_waits()) and time.monotonic() < deadline:
            time.sleep(0.005)
        blocked.append(not awarded.is_set() and lock_waits() > 0)
        return real(user_id)

    def award():
        try:
            assert holding.wait(WAIT), "the backfill never reached the user's rows"
            ref = f"voucher:{uuid.uuid4()}"
            return public.award_direct(source="voucher", source_ref=ref, user_id=learner.user_id, amount=50)
        finally:
            awarded.set()

    monkeypatch.setattr(backfill, "_rows", rows_once_the_award_waits)

    report, result = race(lambda: backfill.backfill_ledger(dry_run=False), award)

    assert blocked == [True], (report, result)
    assert (report.opened, report.held, result.created) == (1, {}, True)
    written = LedgerEntryRow.objects.filter(user_id=learner.user_id).order_by("id")
    assert [(entry.entry_type, entry.amount) for entry in written] == [("opening", 100), ("award", 50)]
    assert balance(learner.user_id) == 150
