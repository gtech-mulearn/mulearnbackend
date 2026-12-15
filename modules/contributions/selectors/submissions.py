"""Submissions: the appraisal queue, a submission's state, and a task by hashtag (issue 0087).
Each returns DTOs and runs a fixed number of queries, whatever the page size."""

from django.db.models import Q

from building_blocks.authz.core import Principal
from modules.contributions.contracts import QueueItemDTO, QueuePage, SubmissionStatusDTO, TaskDTO
from modules.contributions.data.models import KarmaActivityLogRow
from modules.contributions.data.task_snapshot import TaskRow
from modules.contributions.domain.submission import PENDING
from modules.contributions.policies import appraiser_scope
from modules.contributions.selectors.paging import invalid_cursor, page_size

QUEUE_FIELDS = ("id", "user_id", "task_id", "status", "award_generation", "created_at")


def appraisal_queue(principal: Principal, cursor: str | None = None, limit: int = 50) -> QueuePage:
    """Pending submissions the principal may appraise, oldest first, never the principal's own, and
    never one the Discord bot has already approved (its appraiser_approved is TRUE).

    "May appraise" is contributions.appraise (policies.can_appraise): a global Appraiser grant covers
    every submission, an interest-group one the submissions for its group's tasks. ``cursor`` is the
    submission_id ending the previous page. It must be a submission the queue could show this
    principal, in scope and not their own, whatever its status now: any other id is refused.

    Each pending status is read on its own, in (created_at, id) order, so MySQL walks
    idx_karma_activity_log_status_created and stops at the page size instead of sorting every
    pending row; the two short lists are merged here.
    """
    limit = page_size(limit)
    scope = appraiser_scope(principal)
    if scope.empty:
        return QueuePage((), None)

    pending = KarmaActivityLogRow.objects.exclude(user_id=principal.user_id)
    if not scope.everything:
        # The policy compares interest groups exactly; the column's collation doesn't, so recheck.
        tasks = TaskRow.objects.filter(ig_id__in=scope.ig_ids).values_list("id", "ig_id")
        task_ids = [task_id for task_id, ig_id in tasks if ig_id in scope.ig_ids]
        if not task_ids:
            return QueuePage((), None)
        pending = pending.filter(task_id__in=task_ids)
    if cursor is not None:
        # Looked up before the status filter, so a page still resumes after its last row is decided.
        after = pending.filter(id=cursor).values_list("created_at", "id").first()
        if after is None:
            raise invalid_cursor()
        created_at, submission_id = after
        pending = pending.filter(Q(created_at__gt=created_at) | Q(created_at=created_at, id__gt=submission_id))

    rows = []
    for status in sorted(state.value for state in PENDING):
        # A pending row the Discord bot has approved is decided (commands._not_decided_by_the_bot).
        waiting = pending.filter(status=status).exclude(appraiser_approved=True)
        rows += waiting.order_by("created_at", "id").values_list(*QUEUE_FIELDS)[: limit + 1]
    # The same order MySQL used: ids compare case-insensitively under the column's collation.
    rows.sort(key=lambda row: (row[5], row[0].lower()))
    page = tuple(QueueItemDTO(*row) for row in rows[:limit])
    return QueuePage(page, page[-1].submission_id if len(rows) > limit else None)


def submission_status(submission_id: str) -> SubmissionStatusDTO | None:
    """The submission's state, or None if there is no such submission."""
    found = KarmaActivityLogRow.objects.filter(id=submission_id).values_list("id", "status", "award_generation")
    row = found.first()
    return None if row is None else SubmissionStatusDTO(*row)


def _task_for_hashtag(hashtag: str) -> TaskRow | None:
    """The active, undeleted task with this hashtag, or None.

    Like the Discord bot's lookup, the hashtag matches regardless of case (task_list.hashtag's
    collation). Hashtags aren't unique, so an exact-case match wins, then the lowest id.

    Unlike the bot, a deleted task never matches: owners delete a task by setting is_deleted and
    leave active as it was, so active alone would still name it, even over a live task."""
    matches = list(TaskRow.objects.filter(hashtag=hashtag, active=True, is_deleted=False).order_by("id"))
    exact = [task for task in matches if task.hashtag == hashtag]
    return (exact or matches or [None])[0]


def task_id_for_hashtag(hashtag: str) -> str | None:
    """The id of the task with this hashtag (_task_for_hashtag), or None."""
    task = _task_for_hashtag(hashtag)
    return None if task is None else task.id


def task_by_hashtag(hashtag: str) -> TaskDTO | None:
    """The task with this hashtag (_task_for_hashtag), or None."""
    task = _task_for_hashtag(hashtag)
    if task is None:
        return None
    return TaskDTO(
        task_id=task.id,
        hashtag=task.hashtag,
        karma=task.karma,
        bonus_karma=task.bonus_karma,
        bonus_time=task.bonus_time,
        variable_karma=bool(task.variable_karma),
        ig_id=task.ig_id,
        org_id=task.org_id,
    )
