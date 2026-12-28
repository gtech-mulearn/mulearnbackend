"""
The appraisal of a verified intern task: the only step that gives task karma.

    Lead verifies -> PENDING -> an Appraiser approves (karma credited) or returns
    it to the Lead -> an Admin can revert an approval, which puts it back to PENDING.

Every function here locks the task row and checks its state again, so two people
acting at the same moment can't both succeed. They raise AppraisalError with a
message that is safe to show, and must run inside transaction.atomic().
"""
from django.utils.text import Truncator

from db.intern import InternTask, InternTaskAppraisal, UserInternTeamLink
from db.mentor import SystemActionLog
from db.user import User, UserRoleLink
from utils.intern_karma import award_intern_karma, revoke_task_appraisal_karma
from utils.intern_permissions import LEAD_ROLE, holds_role_subquery, working_members
from utils.intern_task_complexity import LEVELS
from utils.intern_task_karma import calculate, ist_date, late_cut, task_days_late, week_of
from utils.types import (
    InternAppraisalRecordStatus, InternHashtag, InternKarmaSource, InternLateReasonStatus,
    InternTaskAppraisalStatus, InternTaskRating, RoleType,
)
from utils.utils import DateTimeUtils

REASON_MAX_LENGTH = 500
PENDING = InternTaskAppraisalStatus.PENDING.value
GOOD = InternTaskRating.GOOD.value

# Why a task needs a person to look at it; bulk approve skips these.
FLAG_OVERRIDDEN = "COMPLEXITY_OVERRIDDEN"
FLAG_LATE = "LATE"
FLAG_NO_QUESTIONNAIRE = "NO_QUESTIONNAIRE"
FLAG_LEAD_RATING = "LEAD_RATING_NOT_GOOD"


class AppraisalError(Exception):
    """The task can't be appraised as asked."""


class AppraisalForbidden(AppraisalError):
    """This person may not appraise this task."""


def appraiser_ids():
    """Everyone who can appraise: active accounts holding the verified Appraiser role."""
    return {
        str(user_id) for user_id in UserRoleLink.objects.filter(
            role__title=RoleType.APPRAISER.value, verified=True, is_active=True,
            user__in=User.objects.all(),  # leaves out suspended accounts
        ).values_list("user_id", flat=True)
    }


def flags(task, days):
    found = []
    if task.complexity_override_reason:
        found.append(FLAG_OVERRIDDEN)
    if days > 0:
        found.append(FLAG_LATE)
    if not task.questionnaire_version:
        found.append(FLAG_NO_QUESTIONNAIRE)
    if (task.lead_suggested_rating or GOOD) != GOOD:
        found.append(FLAG_LEAD_RATING)
    return found


def blocked_reason(task, user_id):
    """Why this person can't appraise the task, or None. Two different people must agree on karma."""
    if str(task.assigned_to_id) == str(user_id):
        return "You can't appraise your own task."
    if task.verified_by_id and str(task.verified_by_id) == str(user_id):
        return "You verified this task, so another Appraiser has to appraise it."
    return None


def _locked(task_id, wanted, message):
    task = InternTask.objects.select_for_update().filter(id=task_id).first()
    if task is None:
        raise AppraisalError("Task not found.")
    if task.appraisal_status != wanted:
        raise AppraisalError(message)
    return task


def _pending(task_id, user_id):
    task = _locked(task_id, PENDING, "This task isn't waiting for appraisal.")
    blocked = blocked_reason(task, user_id)
    if blocked:
        raise AppraisalForbidden(blocked)
    return task


def _log(action, actor_id, task, old_data, new_data, remarks=None):
    SystemActionLog.objects.create(
        action_type=action.value, actor_user_id=actor_id, subject_user_id=task.assigned_to_id,
        entity_name="intern_task", entity_id=task.id, old_data=old_data, new_data=new_data,
        remarks=(remarks or "")[:REASON_MAX_LENGTH] or None,
    )


def approve(task_id, actor_id, rating, complexity=None, late_reason_status=None, reason=None, unflagged_only=False):
    """
    Approve a task, optionally adjusting what the Lead set. Credits the karma and
    returns the InternTaskAppraisal. unflagged_only is for bulk approve.
    """
    task = _pending(task_id, actor_id)
    days = task_days_late(task)
    if unflagged_only and flags(task, days):
        raise AppraisalError("This task has flags, so it has to be appraised on its own.")

    if not complexity:
        if not task.questionnaire_version:
            raise AppraisalError("This task has no complexity questionnaire. Choose the complexity.")
        complexity = task.complexity

    if days == 0:
        if late_reason_status:
            raise AppraisalError("This task isn't late, so there is no reason for a delay to decide on.")
        decision = None
    else:
        decision = late_reason_status or task.late_reason_status
        if not decision:
            # E.g. the leave that covered the delay was cancelled after the Lead verified.
            raise AppraisalError("This task is late. Mark the reason for the delay as accepted or not accepted.")
        # Same rule as for the Lead. Tasks from before the questionnaire had no field for a reason.
        if (
            decision == InternLateReasonStatus.ACCEPTED.value
            and not task.late_reason and task.questionnaire_version
        ):
            raise AppraisalError("The intern gave no reason for the delay, so there is nothing to accept.")

    adjusted = (
        complexity != task.complexity
        or bool(days and task.late_reason_status and decision != task.late_reason_status)
        or bool(task.lead_suggested_rating and rating != task.lead_suggested_rating)
    )
    if adjusted and not reason:
        raise AppraisalError("Give a reason for changing what the Lead set.")

    cut = late_cut(days, decision)
    karma = calculate(complexity, rating, cut)
    year, month, week = week_of(ist_date(task.submitted_at))
    log = award_intern_karma(
        user_id=task.assigned_to_id, karma=karma, source=InternKarmaSource.TASK_APPRAISED.value,
        hashtag=task.hashtag or InternHashtag.TASK_VERIFIED_HASHTAG.value,
        actor_id=actor_id, reason=task.title, task=task, team_id=task.team_id,
    )
    appraisal = InternTaskAppraisal.objects.create(
        task=task, user_id=task.assigned_to_id, team_id=task.team_id, lead_id=task.verified_by_id,
        period_year=year, period_month=month, period_week=week,
        lead_complexity=task.complexity, complexity=complexity, rating=rating,
        days_late=days, late_cut=cut, late_reason_status=decision, karma=karma,
        is_adjusted=adjusted, adjustment_reason=reason if adjusted else None,
        status=InternAppraisalRecordStatus.APPROVED.value, karma_log=log, appraised_by_id=actor_id,
    )
    task.appraisal_status = InternTaskAppraisalStatus.APPROVED.value
    task.appraisal_note = None
    task.karma_awarded = karma
    task.updated_by_id = actor_id
    task.save(update_fields=["appraisal_status", "appraisal_note", "karma_awarded", "updated_by", "updated_at"])

    _log(
        SystemActionLog.ActionType.INTERN_TASK_APPRAISE, actor_id, task,
        {"appraisal_status": PENDING, "complexity": task.complexity,
         "suggested_rating": task.lead_suggested_rating, "late_reason_status": task.late_reason_status},
        {"appraisal_status": task.appraisal_status, "complexity": complexity, "rating": rating,
         "late_reason_status": decision, "days_late": days, "karma": karma},
        appraisal.adjustment_reason,
    )
    if adjusted and task.verified_by_id:
        _notify("INTERN_TASK_ADJUSTED", [task.verified_by_id], task, actor_id, appraisal.id, reason)
    return appraisal


def return_to_lead(task_id, actor_id, note):
    """Send a verified task back to the Lead. It counts as submitted again, with the Appraiser's note."""
    task = _pending(task_id, actor_id)
    recipients = _return_recipients(task)
    verified_by_id = task.verified_by_id
    task.is_verified = False
    task.verified_by_id = None
    task.appraisal_status = InternTaskAppraisalStatus.RETURNED.value
    task.appraisal_note = note
    task.updated_by_id = actor_id
    task.save(update_fields=[
        "is_verified", "verified_by", "appraisal_status", "appraisal_note", "updated_by", "updated_at",
    ])
    _log(
        SystemActionLog.ActionType.INTERN_TASK_APPRAISE, actor_id, task,
        {"appraisal_status": PENDING, "verified_by": verified_by_id},
        {"appraisal_status": task.appraisal_status}, note,
    )
    _notify(
        "INTERN_TASK_RETURNED", recipients, task, actor_id,
        str(DateTimeUtils.get_current_utc_time().timestamp()), note,
    )
    return task


def revert(task_id, actor_id, reason):
    """Undo an approval: take the karma back and put the task back in the queue. Returns the amount."""
    task = _locked(
        task_id, InternTaskAppraisalStatus.APPROVED.value, "Only an appraised task can be reverted."
    )
    taken = revoke_task_appraisal_karma(task, actor_id)
    # The karma log row is deleted above; the appraisal stays as history without it.
    InternTaskAppraisal.objects.filter(
        task_id=task.id, status=InternAppraisalRecordStatus.APPROVED.value
    ).update(
        status=InternAppraisalRecordStatus.REVERTED.value, karma_log=None, reverted_by_id=actor_id,
        reverted_at=DateTimeUtils.get_current_utc_time(), revert_reason=reason,
        updated_at=DateTimeUtils.get_current_utc_time(),
    )
    task.appraisal_status = PENDING
    task.appraisal_note = reason
    task.karma_awarded = 0
    task.updated_by_id = actor_id
    task.save(update_fields=["appraisal_status", "appraisal_note", "karma_awarded", "updated_by", "updated_at"])
    _log(
        SystemActionLog.ActionType.INTERN_TASK_APPRAISE_REVERT, actor_id, task,
        {"appraisal_status": InternTaskAppraisalStatus.APPROVED.value, "karma": taken},
        {"appraisal_status": PENDING, "karma": 0}, reason,
    )
    return taken


def complexity_change(before, after):
    """-1, 0 or 1: did the Appraiser lower, keep or raise the Lead's complexity."""
    difference = LEVELS.index(after) - LEVELS.index(before)
    return (difference > 0) - (difference < 0)


def _return_recipients(task):
    """
    Who can act on a returned task: whoever verified it, while they still lead the
    task's team or are an Admin; else the team's Leads; else the Admins.
    """
    admins = {str(user_id) for user_id in UserRoleLink.objects.filter(
        role__title=RoleType.ADMIN.value, verified=True, is_active=True,
    ).values_list("user_id", flat=True)}
    leads = {str(user_id) for user_id in (
        working_members(UserInternTeamLink.objects.filter(team_id=task.team_id))
        .filter(holds_role_subquery([LEAD_ROLE])).values_list("user_id", flat=True)
    )} if task.team_id else set()
    if task.verified_by_id and str(task.verified_by_id) in leads | admins:
        return [str(task.verified_by_id)]
    # A Lead can't review their own task, so telling only them would leave it stuck.
    return sorted((leads or admins) - {str(task.assigned_to_id)} or admins - {str(task.assigned_to_id)})


def _notify(name, user_ids, task, actor_id, occurrence, note):
    from api.notification.audience import Audience
    from api.notification.service import NotificationService
    from api.notification.types import NotificationType

    if not user_ids:
        return
    NotificationService.dispatch(
        notif_type=NotificationType[name],
        audience=Audience.users(user_ids),
        # notification.description holds 200 characters; the task shows the full note.
        context={"task_title": Truncator(task.title).chars(50), "note": Truncator(note).chars(90)},
        entity_id=str(task.id),
        occurrence=str(occurrence),
        actor_id=str(actor_id),
    )
