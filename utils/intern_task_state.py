"""
How an intern moves their own task between statuses.

The task page and the daily timesheet (create and edit) all write a task's
status. They all go through here, so the first submission time, the late reason
and the proof link can't be skipped by using another form.

A task is "submitted" when its status is COMPLETED or WAITING_FOR_REVIEW. From
then on only the Lead can move it: verify it or send it back.
"""
import datetime
from urllib.parse import urlsplit

from db.intern import InternTask
from db.mentor import SystemActionLog
from utils.intern_task_karma import ist_midnight, leave_spans, task_days_late
from utils.types import InternTaskStatus
from utils.utils import DateTimeUtils

SUBMITTED_STATUSES = InternTaskStatus.submitted()
OUTPUT_LINK_MAX_LENGTH = 500
LATE_REASON_MAX_LENGTH = 1000


class TaskStateError(Exception):
    """A status change that isn't allowed, with a message that is safe to show the caller."""


def is_submitted(task):
    """Handed in and waiting for the Lead."""
    return not task.is_verified and task.status in SUBMITTED_STATUSES


def is_locked(task):
    """
    True once the task has been submitted, even if it was sent back since. The Lead
    can't change the deadline, the complexity or what "done" means any more.
    """
    return bool(task.submitted_at) or task.is_verified or task.status in SUBMITTED_STATUSES


def recorded_submission_time(task):
    """
    When a task from before submitted_at was handed in: the assignee's first logged
    submission. If none was logged (timesheets didn't), its last change, but never
    after the deadline: nothing shows it was late, and the time a Lead takes to
    review must not count against the intern.
    """
    logged = SystemActionLog.objects.filter(
        entity_name="intern_task", entity_id=task.id, actor_user_id=task.assigned_to_id,
        new_data__status__in=SUBMITTED_STATUSES,
    ).order_by("created_at").values_list("created_at", flat=True).first()
    if logged:
        return logged
    if not task.deadline:
        return task.updated_at
    deadline_ends = ist_midnight(task.deadline + datetime.timedelta(days=1)) - datetime.timedelta(seconds=1)
    return min(task.updated_at, deadline_ends)


def fill_submitted_at(task):
    """
    Sets submitted_at on a task that is submitted but has none, without saving.
    Returns True if it was set. Every step that needs the time calls this first.
    """
    if task.submitted_at or not is_submitted(task):
        return False
    task.submitted_at = recorded_submission_time(task)
    return True


def link_error(link):
    """Why `link` can't be a proof-of-work link, or None. It is shown to others as a link, so http(s) only."""
    if not isinstance(link, str) or not link.strip():
        return "output_link is required when submitting a task."
    if len(link) > OUTPUT_LINK_MAX_LENGTH:
        return f"output_link can be at most {OUTPUT_LINK_MAX_LENGTH} characters."
    try:
        parts = urlsplit(link.strip())
    except ValueError:
        parts = None
    if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
        return "output_link must be a link starting with http:// or https://."
    return None


def apply_intern_status(task, status=None, output_link=None, late_reason=None):
    """
    Applies the intern's change to `task` without saving, and returns the names of the
    changed fields. Call with the task row locked. Raises TaskStateError.
    """
    if task.is_verified:
        raise TaskStateError("Task is already verified and cannot be modified.")

    submitting = status in SUBMITTED_STATUSES
    if is_submitted(task) and status and not submitting:
        raise TaskStateError(
            "This task is already submitted. Your Lead has to send it back before you can work on it again."
        )

    fields = ["submitted_at"] if fill_submitted_at(task) else []
    if output_link is not None:
        # An empty link is only fine while the task isn't submitted.
        if output_link != "" or submitting or is_submitted(task):
            error = link_error(output_link)
            if error:
                raise TaskStateError(error)
            output_link = output_link.strip()
        task.output_link = output_link or None
        fields.append("output_link")
    if submitting and link_error(task.output_link):
        raise TaskStateError(link_error(task.output_link))

    if late_reason is not None:
        if not isinstance(late_reason, str):
            raise TaskStateError("late_reason must be text.")
        late_reason = late_reason.strip()
        if len(late_reason) > LATE_REASON_MAX_LENGTH:
            raise TaskStateError(f"late_reason can be at most {LATE_REASON_MAX_LENGTH} characters.")

    if submitting and not task.submitted_at:
        # Whole seconds: the column has none, and MySQL would round 23:59:59.7 up
        # into the next day (and the next week).
        task.submitted_at = DateTimeUtils.get_current_utc_time()
        fields.append("submitted_at")
        if task_days_late(task) > 0 and not late_reason:
            task.submitted_at = None
            raise TaskStateError("This task is past its deadline. Give a reason for the delay (late_reason).")

    # Kept only on a task that really was submitted late; the intern may reword it
    # until the Lead verifies.
    if late_reason and task.submitted_at and task_days_late(task) > 0:
        task.late_reason = late_reason
        fields.append("late_reason")

    if status and status != task.status:
        task.status = status
        fields.append("status")
    return fields


# ----------------------------------------------------------------- timesheets

def timesheet_entry_error(task, status, spans):
    """
    Why a timesheet can't set `task` to `status`, or None. A timesheet has no field for
    the link or the late reason, so those submissions go through the Tasks page.
    `spans` is leave_spans() of the intern.
    """
    if task.is_verified:
        return f"Task '{task.title}' is already verified and cannot be modified."
    if status not in SUBMITTED_STATUSES or is_submitted(task):
        return None
    if link_error(task.output_link):
        return (
            f"Task '{task.title}' requires an output_link before marking {status}. "
            "Submit this from the Tasks page."
        )
    if not task.submitted_at and task_days_late(task, spans, on=DateTimeUtils.get_ist_today()) > 0:
        return f"Task '{task.title}' is past its deadline. Submit this from the Tasks page, with the reason for the delay."
    return None


def apply_timesheet_statuses(user_id, statuses):
    """
    Sets the status of the intern's tasks from {task_id: status}. A task that is already
    submitted or verified keeps its status: the timesheet only records the day's work.
    Call inside transaction.atomic(). Raises TaskStateError if a task changed since it
    was validated and can't be submitted this way any more.
    """
    tasks = list(
        InternTask.objects.select_for_update()
        .filter(id__in=list(statuses), assigned_to_id=user_id).order_by("id")
    )
    spans = leave_spans([user_id]) if tasks else {}
    for task in tasks:
        status = statuses[str(task.id)]
        if task.is_verified or is_submitted(task):
            continue
        error = timesheet_entry_error(task, status, spans)
        if error:
            raise TaskStateError(error)
        fields = apply_intern_status(task, status)
        if fields:
            task.save(update_fields=[*fields, "updated_at"])
