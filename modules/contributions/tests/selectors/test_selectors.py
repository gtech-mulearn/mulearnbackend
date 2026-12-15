"""The contributions selectors against the MySQL schema (issue 0087)."""

import datetime
import json
import uuid

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks import clock
from building_blocks.authz.core import ANONYMOUS, GLOBAL_SCOPE, IG_SCOPE, Grant, Principal
from building_blocks.errors import ValidationFailed
from building_blocks.ids import uuid7_str
from modules.contributions import public
from modules.contributions.contracts import BalanceDTO, EntryDTO, QueueItemDTO, SubmissionStatusDTO
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow
from modules.contributions.policies import APPRAISER

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user
T0 = datetime.datetime(2026, 12, 1, 9, 0, tzinfo=datetime.timezone.utc)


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


def an_interest_group():
    ig_id = str(uuid.uuid4())
    insert("interest_group", id=ig_id, name=f"Probe {ig_id[:8]}", code=ig_id[:8], **audit())
    return ig_id


@pytest.fixture
def world():
    """Two interest groups with a task each, a task with no group, and two learners."""
    type_id = str(uuid.uuid4())
    insert("task_type", id=type_id, title="Probe", **audit())
    groups = [an_interest_group(), an_interest_group()]
    tasks = []
    for ig_id in [*groups, None]:
        task_id = str(uuid.uuid4())
        insert(
            "task_list", id=task_id, hashtag=f"#probe-{task_id[:8]}", title="t", type_id=type_id, ig_id=ig_id, **audit()
        )
        tasks.append(task_id)
    return {"groups": groups, "tasks": tasks, "learners": [a_user(), a_user()]}


def a_submission(task_id, user_id, *, status, created_at=T0, row_id=None, generation=0):
    return KarmaActivityLogRow.objects.create(
        id=row_id or str(uuid.uuid4()),
        user_id=user_id,
        task_id=task_id,
        karma=0,
        status=status,
        award_generation=generation,
        created_by=user_id,
        created_at=created_at,
        updated_by=user_id,
        updated_at=created_at,
    )


def an_entry(user_id, amount, **values):
    entry = LedgerEntryRow(
        entry_uuid=uuid7_str(),
        user_id=user_id,
        entry_type=values.pop("entry_type", LedgerEntryRow.EntryType.AWARD),
        amount=amount,
        source="test",
        source_ref=f"test:{uuid.uuid4()}",
        period="2026-12",
        created_at=clock.now(),
        **values,
    )
    entry.save()
    return entry


def appraiser(*grants):
    return Principal(a_user(), tuple(Grant(APPRAISER, scope, scope_id, "verified") for scope, scope_id in grants))


def queue_ids(page):
    return [item.submission_id for item in page.items]


# Balances


def test_a_balance_is_the_wallets_karma(world):
    learner, other = world["learners"]
    insert("wallet", id=str(uuid.uuid4()), user_id=learner, karma=120, karma_last_updated_at=T0, **audit())

    assert public.get_balance(learner) == BalanceDTO(learner, 120, T0)
    assert public.get_balance(other) == BalanceDTO(other, 0, None)


def test_many_balances_are_one_query(world, django_assert_num_queries):
    with django_assert_num_queries(1):
        balances = public.get_balances([*world["learners"], ADMIN])

    assert set(balances) == {*world["learners"], ADMIN}


def test_the_ledger_balance_is_the_sum_of_entries(world):
    learner, other = world["learners"]
    an_entry(learner, 200)
    an_entry(learner, -50, entry_type=LedgerEntryRow.EntryType.PENALTY)

    assert public.ledger_balance(learner) == 150
    assert public.ledger_balance(other) == 0


# Entries


def test_entries_page_newest_first_and_resume_after_the_cursor(world):
    learner, other = world["learners"]
    entries = [an_entry(learner, amount) for amount in (10, 20, 30, 40, 50)]
    an_entry(other, 99)

    first = public.list_entries(learner, limit=2)
    second = public.list_entries(learner, cursor=first.next_cursor, limit=2)
    last = public.list_entries(learner, cursor=second.next_cursor, limit=2)

    assert [entry.amount for entry in first.entries + second.entries + last.entries] == [50, 40, 30, 20, 10]
    assert first.next_cursor == entries[3].entry_uuid
    assert last.next_cursor is None
    assert first.entries[0] == EntryDTO(
        entries[4].entry_uuid, "award", 50, "2026-12", None, None, first.entries[0].created_at
    )


def test_a_cursor_is_one_of_the_users_own_entries(world):
    learner, other = world["learners"]
    theirs = an_entry(other, 10)

    for cursor in (theirs.entry_uuid, "not-an-entry"):
        with pytest.raises(ValidationFailed, match="cursor"):
            public.list_entries(learner, cursor=cursor)


@pytest.mark.parametrize("limit", [0, 101, -1, True, "10", None])
def test_a_page_holds_one_to_a_hundred(world, limit):
    with pytest.raises(ValueError, match="1 to 100"):
        public.list_entries(world["learners"][0], limit=limit)
    with pytest.raises(ValueError, match="1 to 100"):
        public.appraisal_queue(appraiser((GLOBAL_SCOPE, "")), limit=limit)


# The appraisal queue


def test_the_queue_is_pending_submissions_oldest_first_never_your_own(world):
    learner, other = world["learners"]
    task = world["tasks"][0]
    reviewer = appraiser((GLOBAL_SCOPE, ""))
    second = a_submission(task, learner, status="peer_approved", created_at=T0 + datetime.timedelta(minutes=2))
    first = a_submission(task, other, status="submitted", created_at=T0)
    third = a_submission(task, learner, status="submitted", created_at=T0 + datetime.timedelta(minutes=5))
    a_submission(task, learner, status="approved", generation=1)
    a_submission(task, learner, status="rejected")
    a_submission(task, learner, status=None)  # not classified yet
    a_submission(task, reviewer.user_id, status="submitted")  # the appraiser's own

    page = public.appraisal_queue(reviewer)

    assert queue_ids(page) == [first.id, second.id, third.id]
    assert page.next_cursor is None
    assert page.items[1] == QueueItemDTO(second.id, learner, task, "peer_approved", 0, second.created_at)


def test_the_queue_leaves_out_pending_submissions_the_bot_has_approved(world):
    learner, _ = world["learners"]
    task = world["tasks"][0]
    waiting = a_submission(task, learner, status="submitted")
    refused = a_submission(task, learner, status="peer_approved")
    decided = a_submission(task, learner, status="submitted")
    KarmaActivityLogRow.objects.filter(id=refused.id).update(appraiser_approved=False)
    KarmaActivityLogRow.objects.filter(id=decided.id).update(appraiser_approved=True)

    page = public.appraisal_queue(appraiser((GLOBAL_SCOPE, "")))

    assert sorted(queue_ids(page)) == sorted([waiting.id, refused.id])


def test_an_interest_group_appraiser_sees_their_groups_tasks_only(world):
    learner, _ = world["learners"]
    in_group, out_group, no_group = world["tasks"]
    mine = a_submission(in_group, learner, status="submitted")
    a_submission(out_group, learner, status="submitted")
    a_submission(no_group, learner, status="submitted")

    page = public.appraisal_queue(appraiser((IG_SCOPE, world["groups"][0])))

    assert queue_ids(page) == [mine.id]


def test_without_an_appraiser_grant_the_queue_is_empty_and_free(world, django_assert_num_queries):
    a_submission(world["tasks"][0], world["learners"][0], status="submitted")
    mentor = Principal(a_user(), (Grant("Mentor", GLOBAL_SCOPE, "", "verified"),))
    pending = Principal(a_user(), (Grant(APPRAISER, GLOBAL_SCOPE, "", "pending"),))

    with django_assert_num_queries(0):
        for principal in (ANONYMOUS, mentor, pending):
            assert public.appraisal_queue(principal).items == ()


def test_the_queue_pages_through_ties_in_both_statuses(world):
    learner, _ = world["learners"]
    task = world["tasks"][0]
    ids = sorted(str(uuid.uuid4()) for _ in range(7))
    for index, row_id in enumerate(ids):
        a_submission(task, learner, status=("submitted", "peer_approved")[index % 2], row_id=row_id)
    reviewer = appraiser((GLOBAL_SCOPE, ""))

    seen, cursor = [], None
    while True:
        page = public.appraisal_queue(reviewer, cursor=cursor, limit=3)
        seen += queue_ids(page)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert seen == ids  # one created_at for all: the id breaks the tie


def test_the_queue_pages_when_every_pending_row_has_one_status(world):
    learner, _ = world["learners"]
    rows = [
        a_submission(world["tasks"][0], learner, status="submitted", created_at=T0 + datetime.timedelta(minutes=m))
        for m in range(3)
    ]
    reviewer = appraiser((GLOBAL_SCOPE, ""))

    first = public.appraisal_queue(reviewer, limit=2)
    rest = public.appraisal_queue(reviewer, cursor=first.next_cursor, limit=2)

    assert first.next_cursor == rows[1].id
    assert queue_ids(first) + queue_ids(rest) == [row.id for row in rows]
    assert rest.next_cursor is None


def test_an_unknown_queue_cursor_is_refused(world):
    with pytest.raises(ValidationFailed, match="cursor"):
        public.appraisal_queue(appraiser((GLOBAL_SCOPE, "")), cursor=str(uuid.uuid4()))


def test_a_queue_cursor_is_a_submission_the_appraiser_could_be_shown(world):
    learner, _ = world["learners"]
    in_group, out_group, _ = world["tasks"]
    reviewer = appraiser((IG_SCOPE, world["groups"][0]))
    outside = a_submission(out_group, learner, status="submitted")
    own = a_submission(in_group, reviewer.user_id, status="submitted")
    decided = a_submission(in_group, learner, status="approved", generation=1)
    later = a_submission(in_group, learner, status="submitted", created_at=T0 + datetime.timedelta(minutes=1))

    for cursor in (outside.id, own.id):
        with pytest.raises(ValidationFailed, match="cursor"):
            public.appraisal_queue(reviewer, cursor=cursor)
    # Decided since the page was read, it still ends that page.
    assert queue_ids(public.appraisal_queue(reviewer, cursor=decided.id)) == [later.id]


def test_each_pending_status_is_read_in_index_order(world):
    learner, _ = world["learners"]
    task = world["tasks"][0]
    for minute in range(40):
        for status in ("submitted", "peer_approved", "approved"):
            a_submission(task, learner, status=status, created_at=T0 + datetime.timedelta(minutes=minute))

    with CaptureQueriesContext(connection) as queries:
        public.appraisal_queue(appraiser((GLOBAL_SCOPE, "")), limit=5)

    reads = [query["sql"] for query in queries if "ORDER BY" in query["sql"]]
    assert len(reads) == 2
    for sql in reads:
        with connection.cursor() as cursor:
            cursor.execute(f"EXPLAIN FORMAT=JSON {sql}")
            plan = cursor.fetchone()[0]
        ordering = json.loads(plan)["query_block"]["ordering_operation"]
        assert ordering["using_filesort"] is False, plan
        assert ordering["table"]["key"] == "idx_karma_activity_log_status_created", plan


# Submissions and tasks


def test_a_submissions_status(world):
    row = a_submission(world["tasks"][0], world["learners"][0], status="approved", generation=2)

    assert public.submission_status(row.id) == SubmissionStatusDTO(row.id, "approved", 2)
    assert public.submission_status(str(uuid.uuid4())) is None


def test_a_hashtag_names_its_active_task(world):
    type_id = str(uuid.uuid4())
    insert("task_type", id=type_id, title="Probe", **audit())

    def a_task(hashtag, active=True, is_deleted=False, task_id=None):
        task_id = task_id or str(uuid.uuid4())
        insert(
            "task_list",
            id=task_id,
            hashtag=hashtag,
            title="t",
            type_id=type_id,
            active=active,
            is_deleted=is_deleted,
            **audit(),
        )
        return task_id

    a_task("#retired-probe", active=False)
    a_task("#deleted-probe", is_deleted=True)
    lower = a_task("#case-probe", task_id="00000000-0000-4000-8000-00000000000a")
    exact = a_task("#Case-Probe", task_id="00000000-0000-4000-8000-00000000000b")
    # A deleted task loses to a live one, even with the exact case and the lowest id.
    a_task("#Live-Probe", is_deleted=True, task_id="00000000-0000-4000-8000-00000000000c")
    live = a_task("#live-probe", task_id="00000000-0000-4000-8000-00000000000d")

    assert public.task_id_for_hashtag("#retired-probe") is None
    assert public.task_id_for_hashtag("#deleted-probe") is None
    assert public.task_id_for_hashtag("#no-such-probe") is None
    assert public.task_id_for_hashtag("#Case-Probe") == exact
    assert public.task_id_for_hashtag("#case-probe") == lower
    assert public.task_id_for_hashtag("#CASE-PROBE") == lower  # no exact match: the lowest id
    assert public.task_id_for_hashtag("#Live-Probe") == live


# Query counts


def query_count(call):
    with CaptureQueriesContext(connection) as queries:
        call()
    return len(queries)


def test_each_selector_runs_as_many_queries_at_one_row_as_at_a_hundred(world):
    learner, other = world["learners"]
    entries = [an_entry(learner, 10) for _ in range(5)]
    for index in range(6):
        a_submission(world["tasks"][index % 2], other, status=("submitted", "peer_approved")[index % 2])
    # In both reviewers' scope: the group appraiser sees tasks[0] only.
    first = KarmaActivityLogRow.objects.filter(task_id=world["tasks"][0]).order_by("created_at", "id").first()
    reviewers = [appraiser((GLOBAL_SCOPE, "")), appraiser((IG_SCOPE, world["groups"][0]))]

    for limit_one, limit_hundred in [
        (lambda: public.list_entries(learner, limit=1), lambda: public.list_entries(learner, limit=100)),
        (
            lambda: public.list_entries(learner, cursor=entries[-1].entry_uuid, limit=1),
            lambda: public.list_entries(learner, cursor=entries[-1].entry_uuid, limit=100),
        ),
        *[
            (lambda r=r: public.appraisal_queue(r, limit=1), lambda r=r: public.appraisal_queue(r, limit=100))
            for r in reviewers
        ],
        *[
            (
                lambda r=r: public.appraisal_queue(r, cursor=first.id, limit=1),
                lambda r=r: public.appraisal_queue(r, cursor=first.id, limit=100),
            )
            for r in reviewers
        ],
    ]:
        assert query_count(limit_one) == query_count(limit_hundred)
