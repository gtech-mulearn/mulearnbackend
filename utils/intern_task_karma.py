"""
Karma of an intern task. It is calculated, never typed:

    karma = base(complexity) x rating x (1 - late cut)

so the most a task can earn follows from its complexity. There is no weekly
limit. Weeks only group the appraisal queue: W1 is days 1-7 of the month, W2
8-14, W3 15-21, W4 22-28 and W5 the 29th to the month's end, all in IST. A task
belongs to the week of its first submission.
"""
import calendar
import datetime
from collections import defaultdict

import pytz

from db.intern import InternLeaveRequest
from utils.types import (
    InternLateReasonStatus, InternLeaveStatus, InternLeaveType, InternTaskAppraisalStatus,
    InternTaskRating,
)
from utils.utils import DateTimeUtils

IST = pytz.timezone("Asia/Kolkata")

BASE_KARMA = {"LOW": 50, "MEDIUM": 100, "HIGH": 150, "CRITICAL": 250}
RATING_PERCENT = {
    InternTaskRating.NEEDS_IMPROVEMENT.value: 50,
    InternTaskRating.GOOD.value: 100,
    InternTaskRating.EXCELLENT.value: 120,
}
# (from this many days late, percent taken off), highest first.
LATE_CUTS = [(8, 50), (3, 25), (1, 10)]
# A week's tasks should be appraised within this many days after the week ends.
APPRAISAL_TARGET_DAYS = 3


# ----------------------------------------------------------------- karma

def late_cut(days_late, late_reason_status):
    """Percent taken off. Nothing when the task isn't late or the reason was accepted."""
    if days_late <= 0 or late_reason_status == InternLateReasonStatus.ACCEPTED.value:
        return 0
    return next(cut for days, cut in LATE_CUTS if days_late >= days)


def calculate(complexity, rating, cut=0):
    """
    The karma, rounded to the nearest whole number with an exact half rounded down
    (HIGH, Good, 25% off is 112.5 -> 112). Whole-number maths: round() would send
    some halves up and some down.
    """
    scaled = BASE_KARMA[complexity] * RATING_PERCENT[rating] * (100 - cut)  # karma x 10,000
    return -((10_000 - 2 * scaled) // 20_000)


# ----------------------------------------------------------------- lateness

def ist_date(moment):
    """The IST calendar date of a stored (UTC) datetime."""
    return moment.astimezone(IST).date()


def leave_spans(user_ids):
    """
    {user_id: [(start, end)]} of approved leave, one query for any number of people.
    Only today's leave types count, so old work-from-home rows (a type that was
    removed) never excuse a late task.
    """
    spans = defaultdict(list)
    for user_id, start, end in InternLeaveRequest.objects.filter(
        user_id__in=set(user_ids),
        status=InternLeaveStatus.APPROVED.value,
        leave_type__in=[leave_type.value for leave_type in InternLeaveType],
    ).values_list("user_id", "start_date", "end_date"):
        spans[str(user_id)].append((start, end))
    return spans


def days_late(deadline, submitted_on, spans=()):
    """
    Calendar days after the deadline up to and including the submission day, minus
    the days covered by approved leave. 0 when it wasn't late.
    """
    if deadline is None or submitted_on is None or submitted_on <= deadline:
        return 0
    late = (deadline + datetime.timedelta(days=i) for i in range(1, (submitted_on - deadline).days + 1))
    return sum(1 for day in late if not any(start <= day <= end for start, end in spans))


def task_days_late(task, spans=None, on=None):
    """
    How late a task was first submitted. For a task not submitted yet pass `on` to
    get how late it would be if it were submitted that day. `spans` is the result of
    leave_spans(); without it the leave is read here, and only if it can matter.
    """
    submitted_on = ist_date(task.submitted_at) if task.submitted_at else on
    if days_late(task.deadline, submitted_on) == 0:
        return 0
    if spans is None:
        spans = leave_spans([task.assigned_to_id])
    return days_late(task.deadline, submitted_on, spans.get(str(task.assigned_to_id), ()))


def pending_karma(task, days):
    """
    About how much a verified task will earn: the Lead's suggested rating, else Good.
    None when the task isn't waiting for an appraisal.
    """
    if task.appraisal_status != InternTaskAppraisalStatus.PENDING.value:
        return None
    rating = task.lead_suggested_rating or InternTaskRating.GOOD.value
    return calculate(task.complexity, rating, late_cut(days, task.late_reason_status))


# ----------------------------------------------------------------- weeks

def week_of(day):
    """(year, month, week 1-5) of a date."""
    return day.year, day.month, (day.day - 1) // 7 + 1


def week_range(year, month, week):
    """(first day, last day) of a week. W5 ends with the month; None if the month has no such week."""
    last = calendar.monthrange(year, month)[1]
    first = (week - 1) * 7 + 1
    if not 1 <= week <= 5 or first > last:
        return None
    return datetime.date(year, month, first), datetime.date(year, month, min(week * 7, last))


def appraise_by(year, month, week):
    """The last day of the appraisal target for a week."""
    return week_range(year, month, week)[1] + datetime.timedelta(days=APPRAISAL_TARGET_DAYS)


def ist_midnight(day):
    """The moment an IST date starts, to compare with stored datetimes."""
    return IST.localize(datetime.datetime.combine(day, datetime.time.min))


def overdue_before(today=None):
    """
    Tasks first submitted before this moment belong to a week whose appraisal target
    has passed. Weeks are in order, so one cut-off covers them all.
    """
    today = today or DateTimeUtils.get_ist_today()
    # The last day a week could have ended on for its target to be over by today.
    ended_by = today - datetime.timedelta(days=APPRAISAL_TARGET_DAYS + 1)
    start, end = week_range(*week_of(ended_by))
    return ist_midnight(end + datetime.timedelta(days=1) if end <= ended_by else start)
