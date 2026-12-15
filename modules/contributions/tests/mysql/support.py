"""Rows the backfill and reconciliation tests share: wallets, karma rows and ledger entries."""

import datetime
import uuid

from building_blocks import clock
from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow
from modules.contributions.tests.services.support import a_user, audit, insert

UTC = datetime.timezone.utc


def a_task_with_groups():
    """A task with an organization and an interest group: {"task", "org", "ig"}."""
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


def a_row(
    user_id,
    task_id,
    *,
    karma,
    status,
    generation=0,
    source="legacy",
    ref=None,
    approved=None,
    created_at=None,
    updated_at=None,
):
    """A karma_activity_log row as contributions_classify leaves it (source None: unclassified).

    appraiser_approved is TRUE for an approved or rejected row unless ``approved`` says otherwise.
    ``created_at`` and ``updated_at`` default to now, and updated_at to created_at."""
    row_id = str(uuid.uuid4())
    if source is not None and ref is None:
        ref = f"kal:{row_id}"
    created_at = created_at or clock.now()
    return KarmaActivityLogRow.objects.create(
        id=row_id,
        user_id=user_id,
        task_id=task_id,
        karma=karma,
        appraiser_approved=(status in ("approved", "rejected") or None) if approved is None else approved,
        source=source,
        source_ref=ref,
        status=status,
        award_generation=generation,
        created_by=user_id,
        created_at=created_at,
        updated_by=user_id,
        updated_at=updated_at or created_at,
    )


def an_entry(user_id, *, amount, source, source_ref, submission_id=None, entry_type="award"):
    """An entry a command wrote, appended without moving the wallet."""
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
