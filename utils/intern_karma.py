"""
Intern karma: the only place that writes intern_karma_activity_log.

Intern karma is logged in its own table (InternKarmaActivityLog), not in
karma_activity_log, and is added to the normal wallet. Sources are an appraised
intern task, a daily timesheet and an approved monthly review
(InternKarmaSource). Callers run these inside their own transaction.atomic().
"""
import re
import uuid

from db.intern import InternKarmaActivityLog
from db.task import KarmaActivityLog, TaskList
from utils.karma import change_wallet_karma, notify_karma_change
from utils.types import InternHashtag, InternKarmaSource

INTERN_KARMA_ENTITY = 'intern_karma_activity_log'
HASHTAG_MAX_LENGTH = 75
# What may follow the team prefix: lowercase words joined by single hyphens.
_SLUG = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')


def intern_hashtag_prefix(team):
    """The prefix every task hashtag in this team must start with: #intern-{code}-."""
    return f"#intern-{team.code.lower()}-"


def intern_hashtag_error(hashtag, team):
    """None if hashtag is a valid task hashtag for team, else the error message."""
    prefix = intern_hashtag_prefix(team)
    if len(hashtag) > HASHTAG_MAX_LENGTH:
        return f"Hashtag can be at most {HASHTAG_MAX_LENGTH} characters."
    if not hashtag.startswith(prefix) or not _SLUG.match(hashtag[len(prefix):]):
        return (
            f"Hashtag must start with '{prefix}' followed by lowercase letters, numbers "
            f"and single hyphens, for example '{prefix}login-page'."
        )
    return None


def award_intern_karma(user_id, karma, source, hashtag, actor_id, reason, task=None, team_id=None, monthly_review=None):
    """
    Log intern karma and add it to the wallet. A row is written even for 0
    karma (it shows in the intern's activity feed); the wallet and the
    notification are only touched when karma > 0. Returns the log row.
    """
    log = InternKarmaActivityLog.objects.create(
        id=str(uuid.uuid4()),
        user_id=user_id,
        karma=karma,
        task=task,
        monthly_review=monthly_review,
        hashtag=hashtag,
        source=source,
        team_id=team_id,
        awarded_by_id=actor_id,
        created_by_id=actor_id,
        updated_by_id=actor_id,
    )
    if karma > 0:
        change_wallet_karma(user_id, karma, actor_id)
        notify_karma_change(
            _notification_types().KARMA_AWARDED, user_id, actor_id, reason, karma, log.id,
            entity_type=INTERN_KARMA_ENTITY,
        )
    return log


def _take_back(rows, actor_id, reason):
    """
    Delete the given log rows [(id, user_id, karma)], subtract each one's karma from
    the wallet of the user on the row and notify them. Returns the karma taken back.
    """
    InternKarmaActivityLog.objects.filter(id__in=[row_id for row_id, _, _ in rows]).delete()
    total = 0
    for row_id, user_id, karma in rows:
        if karma > 0:
            change_wallet_karma(user_id, -karma, actor_id)
            notify_karma_change(
                _notification_types().KARMA_REMOVED, user_id, actor_id, reason, karma,
                row_id, entity_type=INTERN_KARMA_ENTITY,
            )
            total += karma
    return total


def _rows(**filters):
    """The matching log rows, read once so what is deleted is exactly what is taken back."""
    return list(InternKarmaActivityLog.objects.filter(**filters).values_list('id', 'user_id', 'karma'))


def revoke_task_appraisal_karma(task, actor_id):
    """Take back the karma an Appraiser's approval gave for `task`. Returns the amount."""
    return _take_back(
        _rows(task_id=task.id, source=InternKarmaSource.TASK_APPRAISED.value), actor_id, task.title
    )


def revoke_monthly_review_karma(review, actor_id):
    """
    Take back what the approval of `review` gave. Reviews approved before the log
    recorded its review gave 0 karma and have no matching row, so nothing is taken.
    """
    return _take_back(
        _rows(monthly_review_id=review.id, source=InternKarmaSource.MONTHLY_REVIEW.value),
        actor_id, "Monthly review approval reverted",
    )


def revoke_intern_task_karma(task, actor_id):
    """
    For tasks verified in the old flow, where verifying gave the karma.
    Take back the karma given when task was verified: delete its log row(s),
    subtract from the wallet and notify. The karma comes off the wallet of the
    user on each log row, who may not be the task's current assignee if the
    task was reassigned after it was verified. Tasks verified before the intern
    log table existed have their row in karma_activity_log instead; that row is
    found the old way and removed. Returns the karma taken back.
    """
    rows = _rows(task_id=task.id, source=InternKarmaSource.TASK_VERIFIED.value)
    if not rows:
        karma, log_id = _revoke_legacy_log(task)
        if karma > 0:
            change_wallet_karma(task.assigned_to_id, -karma, actor_id)
            notify_karma_change(
                _notification_types().KARMA_REMOVED, task.assigned_to_id, actor_id, task.title,
                karma, log_id or task.id,  # the row was in karma_activity_log
            )
        return karma

    return _take_back(rows, actor_id, task.title)


def _revoke_legacy_log(task):
    """
    Remove the karma_activity_log row of a task verified before the intern log
    table. Returns (karma to take off, id of the removed row or None).
    """
    if not task.karma_awarded:
        return 0, None
    old = None
    task_list = TaskList.objects.filter(hashtag=InternHashtag.TASK_VERIFIED_HASHTAG.value).first()
    if task_list:
        old = KarmaActivityLog.objects.filter(
            user_id=task.assigned_to_id, task=task_list, task_message_id=task.id
        ).first() or KarmaActivityLog.objects.filter(
            # Oldest rows have no task_message_id: match on the amount, latest first.
            user_id=task.assigned_to_id, task=task_list, karma=task.karma_awarded
        ).order_by('-created_at').first()
    old_id = old.id if old else None
    if old:
        old.delete()
    # The wallet was credited with karma_awarded either way, so that is what comes off.
    return task.karma_awarded, old_id


def _notification_types():
    from api.notification.types import NotificationType
    return NotificationType
