"""appraise, reverse_award and award_direct against the MySQL schema (issue 0085).

Every test ends by checking that each wallet it made equals the sum of its ledger entries.
"""

import datetime
import uuid

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks import clock
from building_blocks.authz.core import GLOBAL_SCOPE, IG_SCOPE, Grant, NotAllowed, Principal, load_grants
from building_blocks.messaging.models import OutboxEvent
from modules.contributions import public
from modules.contributions.contracts import AwardResult, EntryResult
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.domain.errors import (
    AlreadyReversed,
    EntryNotFound,
    InvalidAmount,
    InvalidDecision,
    InvalidReason,
    InvalidSourceRef,
    InvalidTransition,
    NotReversible,
    SelfApprovalNotAllowed,
    SourceRefTaken,
    StaleGeneration,
    SubmissionNotFound,
    WalletMissing,
)
from modules.contributions.policies import ADMINS, APPRAISER

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user
DAY = datetime.timedelta(days=1)


def insert(table, **values):
    columns = ", ".join(f"`{column}`" for column in values)
    marks = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", list(values.values()))


def audit():
    now = clock.now()
    return {"updated_by": ADMIN, "updated_at": now, "created_by": ADMIN, "created_at": now}


def a_user():
    user_id = str(uuid.uuid4())
    insert(
        "user",
        id=user_id,
        muid=f"probe-{user_id[:8]}@mulearn",
        full_name="Probe",
        email=f"probe-{user_id[:8]}@example.com",
        created_at=clock.now(),
    )
    return user_id


def holding(role, scope_type=GLOBAL_SCOPE, scope_id=""):
    """A principal with one verified grant besides the member grant every active user holds."""
    user_id = a_user()
    return Principal(user_id, (*load_grants(user_id), Grant(role, scope_type, scope_id, "verified")))


@pytest.fixture
def wallets():
    """Opens wallets, and checks each against the ledger when the test ends."""
    opened = []

    def open_wallet(user_id, karma=0):
        insert(
            "wallet", id=str(uuid.uuid4()), user_id=user_id, karma=karma, karma_last_updated_at=clock.now(), **audit()
        )
        opened.append(user_id)

    yield open_wallet
    for user_id in opened:
        assert balance(user_id) == public.ledger_balance(user_id), f"wallet {user_id} drifted from its ledger"


def balance(user_id):
    return WalletRow.objects.get(user_id=user_id).karma


@pytest.fixture
def world(wallets):
    """Two interest groups, a task in each (200 karma), and a learner with a wallet."""
    type_id = str(uuid.uuid4())
    insert("task_type", id=type_id, title="Probe", **audit())
    groups = []
    for _ in range(2):
        ig_id = str(uuid.uuid4())
        insert("interest_group", id=ig_id, name=f"Probe {ig_id[:8]}", code=ig_id[:8], **audit())
        groups.append(ig_id)

    def a_task(ig_id=groups[0], karma=200, **values):
        task_id = str(uuid.uuid4())
        insert(
            "task_list",
            id=task_id,
            hashtag=f"#probe-{task_id[:8]}",
            title="t",
            type_id=type_id,
            karma=karma,
            ig_id=ig_id,
            **values,
            **audit(),
        )
        return task_id

    learner = a_user()
    wallets(learner)
    return {
        "groups": groups,
        "tasks": [a_task(), a_task(groups[1])],
        "a_task": a_task,
        "learner": Principal(learner, load_grants(learner)),
        "appraiser": holding(APPRAISER),
        "admin": holding(ADMINS),
    }


def submit(world, task_id=None, principal=None):
    principal = principal or world["learner"]
    ref = f"app:{uuid.uuid4()}"
    result = public.record_submission(
        principal=principal, task_id=task_id or world["tasks"][0], source="app", source_ref=ref
    )
    return result.submission_id


def approve(world, submission_id, generation=1, **options):
    return public.appraise(
        principal=options.pop("principal", world["appraiser"]),
        submission_id=submission_id,
        expected_generation=generation,
        decision="approve",
        **options,
    )


def reverse(world, entry_id, reason="Awarded twice", principal=None):
    return public.reverse_award(principal=principal or world["admin"], entry_id=entry_id, reason=reason)


def stored(submission_id):
    return KarmaActivityLogRow.objects.get(id=submission_id)


def entries(user_id):
    return list(LedgerEntryRow.objects.filter(user_id=user_id).order_by("id"))


def events(subject):
    return list(OutboxEvent.objects.filter(subject=subject).order_by("id").values_list("type", "envelope"))


def set_flag(submission_id, value):
    KarmaActivityLogRow.objects.filter(id=submission_id).update(appraiser_approved=value)


# appraise: approval


def test_an_approval_awards_the_tasks_karma_once(world):
    learner, appraiser = world["learner"].user_id, world["appraiser"].user_id
    submission_id = submit(world)
    row = stored(submission_id)

    result = approve(world, submission_id)

    [entry] = entries(learner)
    assert result == AwardResult(submission_id, "approved", 1, entry.entry_uuid, 200, created=True)
    assert (entry.entry_type, entry.amount, entry.submission_id, entry.source, entry.source_ref) == (
        "award",
        200,
        submission_id,
        "app",
        row.source_ref,
    )
    assert (entry.period, entry.ig_id, entry.org_id, entry.created_by) == (
        clock.period_key(clock.now()),
        world["groups"][0],
        None,
        appraiser,
    )
    assert balance(learner) == 200
    row = stored(submission_id)
    assert (row.status, row.award_generation, row.karma) == ("approved", 1, 200)
    assert (row.appraiser_approved, row.appraiser_approved_by, row.updated_by) == (True, appraiser, appraiser)
    recorded, approved = events(f"submission:{submission_id}")
    assert recorded[0] == "contributions.submission_recorded"
    assert approved[0] == "contributions.submission_approved"
    assert approved[1]["data"] == {
        "user_id": learner,
        "task_id": world["tasks"][0],
        "generation": 1,
        "amount": 200,
    }
    [(event_type, envelope)] = events(f"karma_entry:{entry.entry_uuid}")
    assert event_type == "contributions.karma_awarded"
    assert envelope["data"] == {
        "user_id": learner,
        "amount": 200,
        "period": entry.period,
        "submission_id": submission_id,
    }


def test_a_replayed_approval_returns_its_award_and_writes_nothing(world):
    submission_id = submit(world)
    first = approve(world, submission_id)

    again = approve(world, submission_id)

    assert again == AwardResult(submission_id, "approved", 1, first.entry_id, 200, created=False)
    assert len(entries(world["learner"].user_id)) == 1
    assert balance(world["learner"].user_id) == 200
    assert len(events(f"submission:{submission_id}")) == 2


@pytest.mark.parametrize("generation", [2, 0])
def test_a_stale_generation_changes_nothing(world, generation):
    submission_id = submit(world)

    with pytest.raises((StaleGeneration, ValueError)):
        approve(world, submission_id, generation=generation)

    assert stored(submission_id).status == "submitted"
    assert entries(world["learner"].user_id) == []


def test_an_approval_of_an_approved_award_at_the_next_generation_is_stale(world):
    submission_id = submit(world)
    approve(world, submission_id)

    with pytest.raises(StaleGeneration):
        approve(world, submission_id, generation=2)

    assert len(entries(world["learner"].user_id)) == 1


def test_an_interest_group_appraiser_decides_their_groups_tasks_only(world):
    group_appraiser = holding(APPRAISER, IG_SCOPE, world["groups"][0])
    theirs, other = submit(world, world["tasks"][0]), submit(world, world["tasks"][1])

    with pytest.raises(NotAllowed):
        approve(world, other, principal=group_appraiser)
    result = approve(world, theirs, principal=group_appraiser)

    assert stored(other).status == "submitted"
    assert result.created


def test_a_task_with_no_interest_group_needs_a_global_appraiser(world):
    submission_id = submit(world, world["a_task"](ig_id=None))

    with pytest.raises(NotAllowed):
        approve(world, submission_id, principal=holding(APPRAISER, IG_SCOPE, world["groups"][0]))
    approve(world, submission_id)

    [entry] = entries(world["learner"].user_id)
    assert entry.ig_id is None


def test_without_an_appraiser_grant_nothing_is_read_or_locked(world):
    submission_id = submit(world)

    with CaptureQueriesContext(connection) as queries, pytest.raises(NotAllowed):
        approve(world, submission_id, principal=world["learner"])

    assert not [query for query in queries.captured_queries if "karma_activity_log" in query["sql"]]


def test_an_appraiser_cannot_decide_their_own_submission(world, wallets):
    appraiser = world["appraiser"]
    wallets(appraiser.user_id)
    submission_id = submit(world, principal=appraiser)

    with pytest.raises(SelfApprovalNotAllowed):
        approve(world, submission_id)

    assert entries(appraiser.user_id) == []


def test_a_submission_the_bot_approved_is_refused(world):
    submission_id = submit(world)
    set_flag(submission_id, True)  # the bot approved it after it was classified

    with pytest.raises(InvalidTransition):
        approve(world, submission_id)
    with pytest.raises(InvalidTransition):
        public.appraise(
            principal=world["appraiser"], submission_id=submission_id, expected_generation=1, decision="reject"
        )

    assert entries(world["learner"].user_id) == []
    assert stored(submission_id).status == "submitted"


@pytest.mark.parametrize(("closes", "amount"), [(DAY, 250), (-DAY, 200)])
def test_a_submission_before_the_bonus_closes_earns_the_bonus(world, closes, amount):
    task_id = world["a_task"](bonus_karma=50, bonus_time=clock.now() + closes)
    submission_id = submit(world, task_id)

    result = approve(world, submission_id)

    assert (result.amount, stored(submission_id).karma, balance(world["learner"].user_id)) == (amount, amount, amount)


def test_a_variable_karma_task_awards_the_appraisers_amount(world):
    task_id = world["a_task"](variable_karma=True)
    first, second = submit(world, task_id), submit(world, task_id)

    with pytest.raises(InvalidAmount):
        approve(world, first)
    result = approve(world, second, amount=75)

    assert result.amount == 75
    assert stored(first).status == "submitted"


def test_a_fixed_karma_task_takes_no_amount(world):
    submission_id = submit(world)

    with pytest.raises(InvalidAmount):
        approve(world, submission_id, amount=500)

    assert entries(world["learner"].user_id) == []


def test_an_approval_needs_the_learners_wallet(world):
    learner = a_user()
    submission_id = submit(world, principal=Principal(learner, load_grants(learner)))

    with pytest.raises(WalletMissing):
        approve(world, submission_id)

    assert stored(submission_id).status == "submitted"
    assert entries(learner) == []
    assert len(events(f"submission:{submission_id}")) == 1


def test_an_unknown_decision_or_submission_is_refused(world):
    submission_id = submit(world)

    with pytest.raises(InvalidDecision):
        public.appraise(
            principal=world["appraiser"], submission_id=submission_id, expected_generation=1, decision="Approve"
        )
    with pytest.raises(SubmissionNotFound):
        approve(world, str(uuid.uuid4()))


# appraise: rejection


def test_a_rejection_writes_no_entry(world):
    submission_id = submit(world)

    def reject():
        return public.appraise(
            principal=world["appraiser"], submission_id=submission_id, expected_generation=1, decision="reject"
        )

    result = reject()
    again = reject()

    assert result == AwardResult(submission_id, "rejected", 0, None, 0, created=True)
    assert again == AwardResult(submission_id, "rejected", 0, None, 0, created=False)
    row = stored(submission_id)
    assert (row.status, row.karma, row.appraiser_approved, row.appraiser_approved_by) == (
        "rejected",
        0,
        False,
        world["appraiser"].user_id,
    )
    assert entries(world["learner"].user_id) == []
    assert [event_type for event_type, _ in events(f"submission:{submission_id}")] == [
        "contributions.submission_recorded",
        "contributions.submission_rejected",
    ]
    with pytest.raises(InvalidTransition):
        approve(world, submission_id)


def test_a_rejection_takes_no_amount(world):
    submission_id = submit(world)

    with pytest.raises(InvalidAmount):
        public.appraise(
            principal=world["appraiser"],
            submission_id=submission_id,
            expected_generation=1,
            decision="reject",
            amount=10,
        )

    assert stored(submission_id).status == "submitted"


# reverse_award


def test_an_admin_reverses_an_award(world):
    learner, admin = world["learner"].user_id, world["admin"].user_id
    submission_id = submit(world)
    award = approve(world, submission_id)

    result = reverse(world, award.entry_id, reason="  Awarded twice  ")

    original, reversal = entries(learner)
    assert (result.entry_id, result.reversed_entry_id, result.amount) == (reversal.entry_uuid, award.entry_id, -200)
    assert (reversal.entry_type, reversal.amount, reversal.source, reversal.source_ref) == (
        "reversal",
        -200,
        "reversal",
        f"reversal:{original.id}",
    )
    assert (reversal.reverses_entry_id, reversal.submission_id, reversal.period, reversal.ig_id) == (
        original.id,
        submission_id,
        original.period,
        original.ig_id,
    )
    assert (reversal.reason, reversal.created_by) == ("Awarded twice", admin)
    assert balance(learner) == 0
    row = stored(submission_id)
    assert (row.status, row.award_generation, row.karma) == ("reversed", 1, 0)
    assert (row.appraiser_approved, row.appraiser_approved_by, row.updated_by) == (None, None, admin)
    [(event_type, envelope)] = events(f"karma_entry:{reversal.entry_uuid}")
    assert event_type == "contributions.karma_reversed"
    assert envelope["data"] == {
        "user_id": learner,
        "amount": -200,
        "period": original.period,
        "reversed_entry_id": award.entry_id,
        "submission_id": submission_id,
    }


def test_a_reversed_submission_is_awarded_again_as_the_next_generation(world):
    submission_id = submit(world)
    reverse(world, approve(world, submission_id).entry_id)

    with pytest.raises(StaleGeneration):
        approve(world, submission_id, generation=1)
    again = approve(world, submission_id, generation=2)

    award = LedgerEntryRow.objects.get(entry_uuid=again.entry_id)
    assert award.source_ref == f"{stored(submission_id).source_ref}#2"
    assert (again.award_generation, again.amount, balance(world["learner"].user_id)) == (2, 200, 200)


def test_a_reversed_submission_the_bot_approved_again_is_refused(world):
    submission_id = submit(world)
    reverse(world, approve(world, submission_id).entry_id)
    set_flag(submission_id, True)

    with pytest.raises(InvalidTransition):
        approve(world, submission_id, generation=2)


def test_an_award_the_bot_reversed_is_not_reversed_again(world):
    submission_id = submit(world)
    award = approve(world, submission_id)
    set_flag(submission_id, None)  # the bot's reversal, which took the karma back itself

    with pytest.raises(InvalidTransition):
        reverse(world, award.entry_id)

    assert len(entries(world["learner"].user_id)) == 1


def test_an_entry_is_reversed_once(world):
    submission_id = submit(world)
    award = approve(world, submission_id)
    reverse(world, award.entry_id)
    approve(world, submission_id, generation=2)

    with pytest.raises(AlreadyReversed):
        reverse(world, award.entry_id)

    assert LedgerEntryRow.objects.filter(reverses_entry_id__isnull=False, user_id=world["learner"].user_id).count() == 1


def test_a_reversal_is_not_reversible(world):
    reversal = reverse(world, approve(world, submit(world)).entry_id)

    with pytest.raises(NotReversible):
        reverse(world, reversal.entry_id)


def test_only_an_admin_reverses(world):
    award = approve(world, submit(world))

    for principal in (world["appraiser"], world["learner"]):
        with pytest.raises(NotAllowed):
            reverse(world, award.entry_id, principal=principal)

    assert balance(world["learner"].user_id) == 200


@pytest.mark.parametrize("reason", ["", "   ", "x" * 256, None])
def test_a_reversal_needs_a_reason(world, reason):
    award = approve(world, submit(world))

    with pytest.raises(InvalidReason):
        reverse(world, award.entry_id, reason=reason)


def test_an_unknown_entry_is_refused(world):
    with pytest.raises(EntryNotFound):
        reverse(world, str(uuid.uuid4()))


def test_a_reversal_may_leave_the_balance_below_zero(world):
    learner = world["learner"].user_id
    award = approve(world, submit(world))
    # A 150 penalty, as 0086's penalize will write it, with its wallet change.
    LedgerEntryRow(
        entry_uuid=str(uuid.uuid4()),
        user_id=learner,
        entry_type="penalty",
        amount=-150,
        source="penalty",
        source_ref=f"penalty:{uuid.uuid4()}",
        period=clock.period_key(clock.now()),
        created_at=clock.now(),
    ).save()
    WalletRow.objects.filter(user_id=learner).update(karma=50)

    reverse(world, award.entry_id)

    assert balance(learner) == -150


def test_a_reversal_counts_in_the_period_of_the_entry_it_reverses(world):
    # As the bot's reversal does: it zeroes the original row, so the award's month loses it.
    learner = world["learner"].user_id
    entry = LedgerEntryRow(
        entry_uuid=str(uuid.uuid4()),
        user_id=learner,
        entry_type="award",
        amount=30,
        source="voucher",
        source_ref="voucher:old",
        period="2026-10",
        created_at=clock.now(),
    )
    entry.save()
    WalletRow.objects.filter(user_id=learner).update(karma=30)

    reverse(world, entry.entry_uuid)

    [reversal] = LedgerEntryRow.objects.filter(reverses_entry_id=entry.id)
    assert reversal.period == "2026-10"


# award_direct


def test_a_system_award_is_made_once(world):
    learner = world["learner"].user_id

    def award(amount=40):
        return public.award_direct(
            source="voucher", source_ref="voucher:v-1", user_id=learner, amount=amount, reason=" Hackathon "
        )

    first = award()
    again = award()

    [entry] = entries(learner)
    assert first == EntryResult(entry.entry_uuid, 40, created=True)
    assert again == EntryResult(entry.entry_uuid, 40, created=False)
    assert (entry.entry_type, entry.submission_id, entry.org_id, entry.ig_id, entry.created_by, entry.reason) == (
        "award",
        None,
        None,
        None,
        None,
        "Hackathon",
    )
    assert balance(learner) == 40
    [(event_type, envelope)] = events(f"karma_entry:{entry.entry_uuid}")
    assert event_type == "contributions.karma_awarded"
    assert envelope["data"]["submission_id"] is None
    with pytest.raises(SourceRefTaken):
        award(amount=41)


def test_a_system_award_key_another_member_holds_is_refused(world, wallets):
    other = a_user()
    wallets(other)
    public.award_direct(source="lc", source_ref="lc:meeting:m-1", user_id=world["learner"].user_id, amount=10)

    with pytest.raises(SourceRefTaken):
        public.award_direct(source="lc", source_ref="lc:meeting:m-1", user_id=other, amount=10)

    assert entries(other) == []


def test_a_system_award_cannot_take_a_submissions_award_key(world):
    submission_id = submit(world)
    approve(world, submission_id)
    row = stored(submission_id)

    with pytest.raises(SourceRefTaken):
        public.award_direct(source="app", source_ref=row.source_ref, user_id=row.user_id, amount=200)


@pytest.mark.parametrize(
    ("source", "source_ref"),
    [
        ("voucher", "v-1"),
        ("voucher", "voucher:"),
        ("voucher", "voucher:a#2"),
        ("voucher", "voucher:a b"),
        ("reversal", "reversal:1"),
        ("reversal", "voucher:v-1"),
        ("voucher", "reversal:1"),
        ("Voucher", "Voucher:v-1"),
    ],
)
def test_a_system_award_key_is_a_direct_key(world, source, source_ref):
    with pytest.raises(InvalidSourceRef):
        public.award_direct(source=source, source_ref=source_ref, user_id=world["learner"].user_id, amount=10)


def test_a_legacy_award_is_keyed_by_its_karma_log_row(world):
    # Issue 0095's add_karma: source "legacy", the key classify gives the row it writes.
    result = public.award_direct(source="legacy", source_ref="kal:42", user_id=world["learner"].user_id, amount=5)

    assert LedgerEntryRow.objects.get(entry_uuid=result.entry_id).source_ref == "kal:42"


def test_a_reference_a_system_award_holds_takes_no_submission(world):
    public.award_direct(source="app", source_ref="app:held", user_id=world["learner"].user_id, amount=5)

    with pytest.raises(SourceRefTaken):
        public.record_submission(
            principal=world["learner"], task_id=world["tasks"][0], source="app", source_ref="app:held"
        )

    assert not KarmaActivityLogRow.objects.filter(source="app", source_ref="app:held").exists()


def test_an_approval_whose_key_a_system_award_took_meanwhile_is_refused(world):
    submission_id = submit(world)
    row = stored(submission_id)
    public.award_direct(source="app", source_ref=row.source_ref, user_id=row.user_id, amount=5)

    with pytest.raises(SourceRefTaken):
        approve(world, submission_id)

    row = stored(submission_id)
    assert (row.status, row.award_generation, row.karma) == ("submitted", 0, 0)
    assert balance(row.user_id) == 5
    assert len(events(f"submission:{submission_id}")) == 1


def test_a_system_award_needs_an_amount_above_zero_and_a_wallet(world):
    with pytest.raises(InvalidAmount):
        public.award_direct(source="voucher", source_ref="voucher:v-2", user_id=world["learner"].user_id, amount=0)
    with pytest.raises(WalletMissing):
        public.award_direct(source="voucher", source_ref="voucher:v-3", user_id=a_user(), amount=10)


def test_an_admin_reverses_a_system_award(world):
    learner = world["learner"].user_id
    award = public.award_direct(source="voucher", source_ref="voucher:v-4", user_id=learner, amount=40)

    result = reverse(world, award.entry_id)

    assert result.amount == -40
    assert balance(learner) == 0
    # No submission state stops a second reversal here: the ledger does, under the wallet lock.
    with pytest.raises(AlreadyReversed):
        reverse(world, award.entry_id)
