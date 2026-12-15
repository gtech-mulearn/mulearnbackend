"""record_submission and peer_approve against the MySQL schema (issue 0084).

Principals are loaded from the database with load_grants, as principal_of() loads them, so the
member grant every active user holds is the real one.
"""

import datetime
import uuid

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks import clock
from building_blocks.authz.core import NotAllowed, Principal, load_grants
from building_blocks.messaging.models import OutboxEvent
from modules.contributions import public
from modules.contributions.contracts import SubmissionResult
from modules.contributions.data.models import KarmaActivityLogRow
from modules.contributions.domain.errors import (
    InvalidProof,
    InvalidSourceRef,
    InvalidTransition,
    SelfApprovalNotAllowed,
    SourceRefTaken,
    SubmissionNotFound,
    TaskNotAvailable,
)
from modules.contributions.services import commands

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user
MESSAGE = "1187423351283728434"
T0 = datetime.datetime(2026, 12, 1, 9, 0, tzinfo=datetime.timezone.utc)


def insert(table, **values):
    columns = ", ".join(f"`{column}`" for column in values)
    marks = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", list(values.values()))


def audit():
    now = clock.now()
    return {"updated_by": ADMIN, "updated_at": now, "created_by": ADMIN, "created_at": now}


def a_user(**standing):
    user_id = str(uuid.uuid4())
    insert(
        "user",
        id=user_id,
        muid=f"probe-{user_id[:8]}@mulearn",
        full_name="Probe",
        email=f"probe-{user_id[:8]}@example.com",
        created_at=clock.now(),
        **standing,
    )
    return user_id


def member(**standing):
    """A principal as principal_of() would load it."""
    user_id = a_user(**standing)
    return Principal(user_id=user_id, grants=load_grants(user_id))


@pytest.fixture
def tasks():
    """Three tasks of one type: the first two active, the third inactive."""
    type_id = str(uuid.uuid4())
    insert("task_type", id=type_id, title="Probe", **audit())
    ids = []
    for active in (True, True, False):
        task_id = str(uuid.uuid4())
        insert(
            "task_list",
            id=task_id,
            hashtag=f"#probe-{task_id[:8]}",
            title="t",
            type_id=type_id,
            karma=200,
            active=active,
            **audit(),
        )
        ids.append(task_id)
    return ids


def events(submission_id):
    return list(
        OutboxEvent.objects.filter(subject=f"submission:{submission_id}").order_by("id").values_list("type", "envelope")
    )


def stored(submission_id):
    return KarmaActivityLogRow.objects.get(id=submission_id)


# record_submission


def test_a_member_records_a_submission(tasks):
    learner = member()

    result = public.record_submission(
        principal=learner, task_id=tasks[0], source="web", source_ref="web:req-1", proof=" https://example.com/p "
    )

    row = stored(result.submission_id)
    assert result == SubmissionResult(result.submission_id, "submitted", 0, created=True)
    assert (row.user_id, row.task_id, row.karma, row.status, row.award_generation) == (
        learner.user_id,
        tasks[0],
        0,
        "submitted",
        0,
    )
    assert (row.source, row.source_ref, row.task_message_id, row.proof_link) == (
        "web",
        "web:req-1",
        None,
        "https://example.com/p",
    )
    assert (row.peer_approved, row.appraiser_approved, row.created_by, row.updated_by) == (
        None,
        None,
        learner.user_id,
        learner.user_id,
    )
    [(event_type, envelope)] = events(result.submission_id)
    assert event_type == "contributions.submission_recorded"
    assert envelope["type"] == "org.mulearn.contributions.submission_recorded.v1"
    assert envelope["data"] == {"user_id": learner.user_id, "task_id": tasks[0], "channel": "web"}


def test_recording_a_reference_again_returns_its_submission_and_writes_nothing(tasks):
    learner = member()
    first = public.record_submission(principal=learner, task_id=tasks[0], source="app", source_ref="app:r-1")

    again = public.record_submission(principal=learner, task_id=tasks[0], source="app", source_ref="app:r-1")

    assert again == SubmissionResult(first.submission_id, "submitted", 0, created=False)
    assert KarmaActivityLogRow.objects.filter(source="app", source_ref="app:r-1").count() == 1
    assert len(events(first.submission_id)) == 1


def test_a_replay_still_returns_its_submission_after_the_task_closes(tasks):
    learner = member()
    first = public.record_submission(principal=learner, task_id=tasks[0], source="app", source_ref="app:r-2")
    with connection.cursor() as cursor:
        cursor.execute("UPDATE task_list SET active = FALSE WHERE id = %s", [tasks[0]])

    again = public.record_submission(principal=learner, task_id=tasks[0], source="app", source_ref="app:r-2")

    assert (again.submission_id, again.created) == (first.submission_id, False)


@pytest.mark.parametrize("other", ["user", "task"])
def test_a_reference_another_submission_holds_is_refused(tasks, other):
    owner = member()
    public.record_submission(principal=owner, task_id=tasks[0], source="app", source_ref="app:r-3")
    principal, task_id = (member(), tasks[0]) if other == "user" else (owner, tasks[1])

    with pytest.raises(SourceRefTaken):
        public.record_submission(principal=principal, task_id=task_id, source="app", source_ref="app:r-3")

    assert KarmaActivityLogRow.objects.filter(source="app", source_ref="app:r-3").count() == 1


def test_a_reference_recorded_after_the_first_read_is_a_replay(tasks, monkeypatch):
    # The race 0088 runs with two threads: the plain read misses a row another request has just
    # committed, the insert hits the UNIQUE key, and the locking read finds that row.
    learner = member()
    first = public.record_submission(principal=learner, task_id=tasks[0], source="app", source_ref="app:r-4")
    real = commands._recorded
    monkeypatch.setattr(
        commands, "_recorded", lambda source, ref, lock=False: real(source, ref, lock=True) if lock else None
    )

    again = public.record_submission(principal=learner, task_id=tasks[0], source="app", source_ref="app:r-4")

    assert (again.submission_id, again.created) == (first.submission_id, False)
    assert len(events(first.submission_id)) == 1


def test_a_discord_submission_names_its_message_and_task(tasks):
    learner = member()

    result = public.record_submission(
        principal=learner, task_id=tasks[0], source="discord", source_ref=f"discord:{MESSAGE}:{tasks[0]}"
    )

    assert stored(result.submission_id).task_message_id == MESSAGE


def test_a_skip_level_message_is_a_submission_per_task(tasks):
    learner = member()

    results = [
        public.record_submission(
            principal=learner, task_id=task_id, source="discord", source_ref=f"discord:{MESSAGE}:{task_id}"
        )
        for task_id in tasks[:2]
    ]

    assert len({result.submission_id for result in results}) == 2
    assert all(result.created for result in results)


@pytest.mark.parametrize(
    "source_ref",
    [
        f"discord:{MESSAGE}",  # the message alone
        f"discord:{MESSAGE}:another-task",  # not the task submitted
        "discord:0123:task",  # not a snowflake
    ],
)
def test_a_discord_reference_must_name_its_message_and_the_task_submitted(tasks, source_ref):
    with pytest.raises(InvalidSourceRef):
        public.record_submission(principal=member(), task_id=tasks[0], source="discord", source_ref=source_ref)

    assert not KarmaActivityLogRow.objects.filter(task_id=tasks[0]).exists()


@pytest.mark.parametrize(
    ("source", "source_ref"), [("web", "app:r-5"), ("web", "web:"), ("web", "web:a#b"), ("Web", "Web:r"), ("web", "")]
)
def test_an_invalid_reference_is_refused(tasks, source, source_ref):
    with pytest.raises(InvalidSourceRef):
        public.record_submission(principal=member(), task_id=tasks[0], source=source, source_ref=source_ref)


@pytest.mark.parametrize(
    "proof", ["", "   ", "https://example.com/" + "x" * 481, 7, "not a link", "ftp://example.com/p", "javascript:x"]
)
def test_an_invalid_proof_is_refused(tasks, proof):
    with pytest.raises(InvalidProof):
        public.record_submission(principal=member(), task_id=tasks[0], source="web", source_ref="web:r-6", proof=proof)


def test_a_task_id_must_match_exactly(tasks):
    # task_list.id folds case; the reference doesn't, so another case would be a second key.
    with pytest.raises(TaskNotAvailable):
        public.record_submission(principal=member(), task_id=tasks[0].upper(), source="web", source_ref="web:r-9")


def test_an_inactive_deleted_or_unknown_task_takes_no_submission(tasks):
    with connection.cursor() as cursor:
        cursor.execute("UPDATE task_list SET is_deleted = TRUE WHERE id = %s", [tasks[1]])

    for task_id in (tasks[2], tasks[1], str(uuid.uuid4())):
        with pytest.raises(TaskNotAvailable):
            public.record_submission(principal=member(), task_id=task_id, source="web", source_ref=f"web:{task_id}")

    assert not KarmaActivityLogRow.objects.filter(source="web", source_ref__startswith="web:").exists()


@pytest.mark.parametrize(
    "standing", [{"suspended_at": "2026-12-01 09:00:00", "suspended_by": ADMIN}, {"deleted_at": "2026-12-01 09:00:00"}]
)
def test_a_suspended_or_deleted_user_records_nothing(tasks, standing):
    with pytest.raises(NotAllowed):
        public.record_submission(principal=member(**standing), task_id=tasks[0], source="web", source_ref="web:r-7")


def test_a_principal_without_the_member_grant_records_nothing(tasks):
    with pytest.raises(NotAllowed):
        public.record_submission(
            principal=Principal(user_id=a_user()), task_id=tasks[0], source="web", source_ref="web:r-8"
        )


# peer_approve


def a_submission(task_id, user_id, *, status="submitted", generation=0, peer=None, appraiser=None):
    row = KarmaActivityLogRow.objects.create(
        id=str(uuid.uuid4()),
        user_id=user_id,
        task_id=task_id,
        karma=0,
        peer_approved=peer,
        appraiser_approved=appraiser,
        status=status,
        award_generation=generation,
        created_by=user_id,
        created_at=T0,
        updated_by=user_id,
        updated_at=T0,
    )
    return row.id


def test_a_member_peer_approves_another_members_submission(tasks):
    owner, peer = member(), member()
    submission_id = a_submission(tasks[0], owner.user_id, peer=False)  # a red flag, since taken off

    result = public.peer_approve(principal=peer, submission_id=submission_id)

    row = stored(submission_id)
    assert result == SubmissionResult(submission_id, "peer_approved", 0, created=True)
    assert (row.status, row.peer_approved, row.peer_approved_by, row.updated_by) == (
        "peer_approved",
        True,
        peer.user_id,
        peer.user_id,
    )
    assert row.appraiser_approved is None
    [(event_type, envelope)] = events(submission_id)
    assert event_type == "contributions.submission_peer_approved"
    assert envelope["data"] == {"user_id": owner.user_id, "task_id": tasks[0], "approver_id": peer.user_id}


def test_a_second_peer_approval_changes_nothing(tasks):
    owner, first, second = member(), member(), member()
    submission_id = a_submission(tasks[0], owner.user_id)
    public.peer_approve(principal=first, submission_id=submission_id)

    again = public.peer_approve(principal=second, submission_id=submission_id)

    assert again == SubmissionResult(submission_id, "peer_approved", 0, created=False)
    assert stored(submission_id).peer_approved_by == first.user_id
    assert len(events(submission_id)) == 1


def test_nobody_peer_approves_their_own_submission(tasks):
    owner = member()
    submission_id = a_submission(tasks[0], owner.user_id)

    with pytest.raises(SelfApprovalNotAllowed):
        public.peer_approve(principal=owner, submission_id=submission_id)

    assert stored(submission_id).status == "submitted"


@pytest.mark.parametrize(("status", "generation"), [("approved", 1), ("rejected", 0), ("reversed", 1)])
def test_a_decided_submission_takes_no_peer_approval(tasks, status, generation):
    submission_id = a_submission(tasks[0], a_user(), status=status, generation=generation, appraiser=True)

    with pytest.raises(InvalidTransition):
        public.peer_approve(principal=member(), submission_id=submission_id)

    assert events(submission_id) == []


def test_a_submission_the_bot_approved_after_classification_takes_no_peer_approval(tasks):
    owner = member()
    submission_id = a_submission(tasks[0], owner.user_id, appraiser=True)  # still "submitted"

    with pytest.raises(InvalidTransition, match="bot has already decided"):
        public.peer_approve(principal=member(), submission_id=submission_id)
    with pytest.raises(SelfApprovalNotAllowed):  # the state machine's checks come first
        public.peer_approve(principal=owner, submission_id=submission_id)

    assert (stored(submission_id).status, events(submission_id)) == ("submitted", [])


def test_an_unclassified_row_takes_no_peer_approval(tasks):
    submission_id = a_submission(tasks[0], a_user(), status=None)

    with pytest.raises(InvalidTransition, match="classified"):
        public.peer_approve(principal=member(), submission_id=submission_id)


@pytest.mark.parametrize("submission_id", [str(uuid.uuid4()), ""])
def test_an_unknown_submission_is_not_found(submission_id):
    with pytest.raises(SubmissionNotFound):
        public.peer_approve(principal=member(), submission_id=submission_id)


def test_a_suspended_member_peer_approves_nothing(tasks):
    submission_id = a_submission(tasks[0], a_user())

    with pytest.raises(NotAllowed):
        public.peer_approve(principal=member(suspended_at="2026-12-01 09:00:00"), submission_id=submission_id)

    assert stored(submission_id).status == "submitted"


def test_a_peer_approval_locks_the_submission_first(tasks):
    submission_id = a_submission(tasks[0], a_user())

    with CaptureQueriesContext(connection) as queries:
        public.peer_approve(principal=member(), submission_id=submission_id)

    reads = [query["sql"] for query in queries if "karma_activity_log" in query["sql"] and "SELECT" in query["sql"]]
    assert reads and reads[0].endswith("FOR UPDATE")
