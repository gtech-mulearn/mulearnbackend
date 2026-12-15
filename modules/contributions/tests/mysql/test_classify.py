"""contributions_classify against the MySQL schema (issue 0093)."""

import io
import uuid

import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks import clock
from modules.contributions.data.models import KarmaActivityLogRow
from modules.contributions.services import classify as service
from modules.contributions.services.classify import classify_karma_log

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user
WRITTEN = ("source", "source_ref", "status", "award_generation")


def insert(table, **values):
    columns = ", ".join(f"`{column}`" for column in values)
    marks = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", list(values.values()))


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


@pytest.fixture
def tasks():
    """Two tasks: karma rows need a task_list row, which needs a task_type."""
    now = clock.now()
    type_id = str(uuid.uuid4())
    audit = {"updated_by": ADMIN, "updated_at": now, "created_by": ADMIN, "created_at": now}
    insert("task_type", id=type_id, title="Probe", **audit)
    ids = []
    for name in ("first", "second"):
        task_id = str(uuid.uuid4())
        insert("task_list", id=task_id, hashtag=f"#probe-{name}", title=name, type_id=type_id, **audit)
        ids.append(task_id)
    # The report covers the whole table, so these tests own it.
    assert not KarmaActivityLogRow.objects.exists()
    return ids


def a_row(task_id, *, row_id=None, user_id=ADMIN, karma=0, message=None, peer=None, appraiser=None, **values):
    now = clock.now()
    return KarmaActivityLogRow.objects.create(
        id=row_id or str(uuid.uuid4()),
        user_id=user_id,
        task_id=task_id,
        karma=karma,
        task_message_id=message,
        peer_approved=peer,
        appraiser_approved=appraiser,
        created_by=user_id,
        created_at=now,
        updated_by=user_id,
        updated_at=now,
        **values,
    )


def written(row):
    return KarmaActivityLogRow.objects.values_list(*WRITTEN).get(id=row.id)


UNCLASSIFIED = (None, None, None, 0)


def test_each_row_gets_its_reference_status_and_generation(tasks):
    first, _ = tasks
    awarded = a_row(first, message="1187423351283728434", peer=True, appraiser=True, karma=200)
    waiting = a_row(first, message="1187423351283728435", peer=True)
    red_flagged = a_row(first, message="1187423351283728436", peer=False)
    dashboard = a_row(first, message="none", peer=True, appraiser=True, karma=50)
    circle = a_row(first, message="AUTO_APPROVED", peer=True, appraiser=True, karma=20)
    imported = a_row(first, appraiser=True, karma=0)
    penalty = a_row(first, message="1187423351283728437", appraiser=True, karma=-5)

    report = classify_karma_log(dry_run=False)

    assert written(awarded) == ("discord", f"discord:1187423351283728434:{first}", "approved", 1)
    assert written(waiting) == ("discord", f"discord:1187423351283728435:{first}", "peer_approved", 0)
    assert written(red_flagged) == ("discord", f"discord:1187423351283728436:{first}", "submitted", 0)
    assert written(dashboard) == ("legacy", f"kal:{dashboard.id}", "approved", 1)
    assert written(circle) == ("legacy", f"kal:{circle.id}", "approved", 1)
    assert written(imported) == ("legacy", f"kal:{imported.id}", "approved", 1)
    assert written(penalty) == ("discord", f"discord:1187423351283728437:{first}", "rejected", 0)
    assert report.classified == {
        ("discord", "approved"): 1,
        ("discord", "peer_approved"): 1,
        ("discord", "submitted"): 1,
        ("discord", "rejected"): 1,
        ("legacy", "approved"): 3,
    }
    assert (report.scanned, report.not_a_message, report.finished) == (7, 2, True)


def test_the_dry_run_writes_nothing_and_reports_the_same(tasks):
    first, _ = tasks
    rows = [a_row(first, message="1187423351283728434", appraiser=True, karma=200), a_row(first, peer=True)]

    dry = classify_karma_log()

    assert [written(row) for row in rows] == [UNCLASSIFIED, UNCLASSIFIED]
    assert dry.dry_run and dry.classified == {("discord", "approved"): 1, ("legacy", "peer_approved"): 1}
    assert classify_karma_log(dry_run=False).classified == dry.classified


def test_a_second_run_changes_nothing(tasks):
    first, second = tasks
    a_row(first, message="1187423351283728434", appraiser=True, karma=200)
    a_row(first, message="1187423351283728435")
    a_row(first, message="1187423351283728435")  # a collision, left alone both times
    a_row(second, peer=True)
    classify_karma_log(dry_run=False)
    before = sorted(KarmaActivityLogRow.objects.values_list("id", *WRITTEN, "updated_at"))

    again = classify_karma_log(dry_run=False)

    assert sorted(KarmaActivityLogRow.objects.values_list("id", *WRITTEN, "updated_at")) == before
    assert again.classified == {}
    assert (again.already_classified, len(again.collided)) == (2, 2)


def test_a_skip_level_submission_is_a_submission_per_task(tasks):
    first, second = tasks
    rows = [
        a_row(first, message="1187423351283728434", appraiser=True, karma=200),
        a_row(second, message="1187423351283728434"),
    ]

    report = classify_karma_log(dry_run=False)

    assert written(rows[0]) == ("discord", f"discord:1187423351283728434:{first}", "approved", 1)
    assert written(rows[1]) == ("discord", f"discord:1187423351283728434:{second}", "submitted", 0)
    assert report.collisions == {}


def test_rows_of_one_message_and_task_collide_and_are_left_unclassified(tasks):
    first, second = tasks
    twice = [a_row(first, message="1187423351283728435"), a_row(first, message="1187423351283728435")]
    flagged = [
        a_row(second, message="1187423351283728436"),
        a_row(second, message="1187423351283728436", user_id=a_user()),
    ]

    report = classify_karma_log(dry_run=False)

    for row in twice + flagged:
        assert written(row) == UNCLASSIFIED
    kinds = {collision.source_ref: collision.kind for collision in report.collisions.values()}
    assert kinds == {
        f"discord:1187423351283728435:{first}": "duplicate rows",
        f"discord:1187423351283728436:{second}": "different users",
    }
    assert report.collided == {row.id for row in twice + flagged}
    assert report.classified == {}


def test_a_reference_another_row_holds_is_never_taken(tasks):
    first, second = tasks
    holder = a_row(
        first,
        message=None,
        source="discord",
        source_ref=f"discord:1187423351283728434:{second}",
        status="approved",
        award_generation=1,
    )
    newcomer = a_row(second, message="1187423351283728434", appraiser=True, karma=200)

    report = classify_karma_log(dry_run=False)

    assert written(holder) == ("discord", f"discord:1187423351283728434:{second}", "approved", 1)
    assert written(newcomer) == UNCLASSIFIED
    collision = report.collisions[("discord", f"discord:1187423351283728434:{second}")]
    assert collision.row_ids == {holder.id, newcomer.id}
    assert report.already_classified == 1


def test_a_collision_across_batches_is_one_reference(tasks):
    first, _ = tasks
    rows = [a_row(first, message="1187423351283728434"), a_row(first, message="1187423351283728434")]

    report = classify_karma_log(batch_size=1, dry_run=False)

    assert report.batches == 2 and len(report.collisions) == 1
    assert report.collided == {row.id for row in rows}


def test_an_id_that_cant_make_a_key_is_reported(tasks):
    first, _ = tasks
    bad = a_row(first, row_id="kal#7", appraiser=True, karma=10)

    report = classify_karma_log(dry_run=False)

    assert written(bad) == UNCLASSIFIED
    assert list(report.invalid) == ["kal#7"]


def test_a_run_stops_after_max_batches_and_resumes_after_the_last_id(tasks):
    first, _ = tasks
    ids = sorted(str(uuid.uuid4()) for _ in range(5))
    for row_id in ids:
        a_row(first, row_id=row_id, peer=True)

    stopped = classify_karma_log(batch_size=2, max_batches=1, dry_run=False)

    assert (stopped.batches, stopped.last_id, stopped.finished) == (1, ids[1], False)
    assert KarmaActivityLogRow.objects.filter(source__isnull=False).count() == 2

    resumed = classify_karma_log(after_id=stopped.last_id, batch_size=2, dry_run=False)

    assert (resumed.scanned, resumed.batches, resumed.finished) == (3, 2, True)
    assert not KarmaActivityLogRow.objects.filter(source__isnull=True).exists()


def test_a_failed_batch_leaves_the_batches_before_it(tasks, monkeypatch):
    first, _ = tasks
    ids = sorted(str(uuid.uuid4()) for _ in range(4))
    for row_id in ids:
        a_row(first, row_id=row_id, peer=True)
    real = service._classify_batch
    calls = []

    def fail_the_second(rows, report, *, write):
        calls.append(rows)
        real(rows, report, write=write)
        if len(calls) == 2:
            raise RuntimeError("the database went away")

    monkeypatch.setattr(service, "_classify_batch", fail_the_second)

    with pytest.raises(RuntimeError):
        classify_karma_log(batch_size=2, dry_run=False)

    classified = set(KarmaActivityLogRow.objects.filter(source__isnull=False).values_list("id", flat=True))
    assert classified == set(ids[:2])


def test_the_command_is_a_dry_run_unless_told_otherwise(tasks):
    first, _ = tasks
    row = a_row(first, message="1187423351283728434", appraiser=True, karma=200)
    out = io.StringIO()

    call_command("contributions_classify", stdout=out)

    assert written(row) == UNCLASSIFIED
    assert "Dry run: nothing was written" in out.getvalue()
    assert "Would classify: 1" in out.getvalue()

    out = io.StringIO()
    call_command("contributions_classify", "--no-dry-run", "--batch", "100", stdout=out)

    assert written(row) == ("discord", f"discord:1187423351283728434:{first}", "approved", 1)
    assert f"Batch 1 committed: 1 rows, up to id {row.id}" in out.getvalue()
    assert "Classified: 1" in out.getvalue()


def test_the_command_reports_collisions_and_where_to_resume(tasks):
    first, _ = tasks
    ids = sorted(str(uuid.uuid4()) for _ in range(3))
    a_row(first, row_id=ids[0], message="1187423351283728434")
    a_row(first, row_id=ids[1], message="1187423351283728434")
    a_row(first, row_id=ids[2])
    out = io.StringIO()

    call_command("contributions_classify", "--batch", "2", "--max-batches", "1", stdout=out)

    text = out.getvalue()
    assert "Collisions, left unclassified: 2 rows, 1 references" in text
    assert f"discord:1187423351283728434:{first} (duplicate rows): {ids[0]}, {ids[1]}" in text
    assert f"Resume with --after-id {ids[1]}" in text


def test_the_command_names_the_batch_to_resume_after_a_failure(tasks, monkeypatch):
    first, _ = tasks
    ids = sorted(str(uuid.uuid4()) for _ in range(3))
    for row_id in ids:
        a_row(first, row_id=row_id)
    real = service._classify_batch

    def fail_after_the_first(rows, report, *, write):
        if report.batches == 1:
            raise RuntimeError("lock wait timeout")
        real(rows, report, write=write)

    monkeypatch.setattr(service, "_classify_batch", fail_after_the_first)

    with pytest.raises(CommandError, match=f"resume with --after-id {ids[1]}"):
        call_command("contributions_classify", "--no-dry-run", "--batch", "2", stdout=io.StringIO())


def test_a_real_run_locks_its_batch_and_a_dry_run_reads_without_locking(tasks):
    first, _ = tasks
    a_row(first, peer=True)

    for dry_run, locks in ((True, False), (False, True)):
        with CaptureQueriesContext(connection) as queries:
            classify_karma_log(dry_run=dry_run)
        batch_reads = [query["sql"] for query in queries if "ORDER BY" in query["sql"]]
        assert batch_reads and all(sql.endswith("FOR UPDATE") == locks for sql in batch_reads)
