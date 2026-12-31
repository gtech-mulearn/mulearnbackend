"""Checks run on submit: required fields, ownership and claims.

check_submission() returns every problem at once as a field map
({"drive_url": ..., "details": {...}, "members": [...]}), empty when the
submission can be submitted. It must run inside the submit transaction: the
linked meeting, event or CVP task is locked with select_for_update before the
"already claimed" check, so two submits can't claim the same record.
"""
import datetime

from django.utils import timezone

from db.campus_submission import (
    CampusCvpTask,
    CampusProgram,
    CampusSubmission,
    CampusSubmissionIgLink,
    CampusSubmissionUserLink,
)
from db.events import Event
from db.impact_project import ImpactProjectUserLink
from db.learning_circle import CircleMeetingLog
from utils.utils import DateTimeUtils

from .. import queries

Type = CampusSubmission.SubmissionType
UserType = CampusSubmissionUserLink.UserType
REQUIRED = "This field is required."
MUMENT_MIN_DAYS = 30


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _require(errors, row, fields):
    for field in fields:
        if _blank(getattr(row, field)):
            errors[field] = REQUIRED


def _check_dates(errors, start, end, today):
    if start and start > today:
        errors["start_date"] = "Can't be in the future."
    if end and end > today:
        errors["end_date"] = "Can't be in the future."
    if start and end and end < start:
        errors["end_date"] = "Can't be before start_date."


def _live_ig_count(sub):
    return CampusSubmissionIgLink.objects.filter(submission=sub, deleted_at__isnull=True).count()


def _member_problems(org_id, users, label):
    """Members who are suspended or not campus members, as messages."""
    problems = []
    suspended = [u.muid for u in users if u.suspended_at is not None]
    if suspended:
        problems.append(f"Suspended users can't be {label}: {', '.join(suspended)}")
    members = set(queries.campus_member_ids(org_id, [u.id for u in users]))
    outside = [u.muid for u in users if u.id not in members]
    if outside:
        problems.append(f"{label} must be members of the campus: {', '.join(outside)}")
    return problems


def lc_source_errors(program_type, circle_meeting_id, event_id):
    """Mirrors chk_campus_program_source, so the lead gets a 400, not a 500."""
    if program_type == CampusProgram.ProgramType.LC_SESSION and event_id:
        return {"event_id": "Not allowed for an LC session."}
    if program_type == CampusProgram.ProgramType.WORKSHOP and circle_meeting_id:
        return {"circle_meeting_id": "Not allowed for a workshop."}
    return {}


# ── per type: each returns (details errors dict, members errors list) ────────

def _check_lc(sub, today, now):
    program = sub.campus_program
    if program is None:
        return {"program_type": REQUIRED}, []
    errors = {}
    _require(errors, program, ["topic", "mode", "start_date", "end_date", "participant_count"])
    if not program.proof_types_list:
        errors["proof_types"] = "Select at least one."
    if _live_ig_count(sub) != 1:
        errors["ig_id"] = "Select the interest group."
    _check_dates(errors, program.start_date, program.end_date, today)

    if program.program_type == CampusProgram.ProgramType.LC_SESSION:
        if not program.circle_meeting_id:
            errors["circle_meeting_id"] = "Link the LC session this submission is for."
        elif problem := _meeting_problem(sub, program.circle_meeting_id, now):
            errors["circle_meeting_id"] = problem
    else:
        if not program.event_id:
            errors["event_id"] = "Link the workshop event this submission is for."
        elif problem := _event_problem(sub, program.event_id, now):
            errors["event_id"] = problem
    return errors, []


def _meeting_problem(sub, meeting_id, now):
    meeting = CircleMeetingLog.objects.select_for_update().filter(id=meeting_id).first()
    if meeting is None:
        return "Circle meeting not found."
    if meeting.circle_id.org_id != sub.org_id:
        return "This meeting's learning circle belongs to another campus."
    if meeting.meet_time >= now:
        return "This meeting hasn't happened yet."
    if not meeting.is_report_submitted:
        return "Submit the meeting report first."
    if queries.program_claimed("circle_meeting_id", meeting_id, sub.id):
        return "Another submission already claims this meeting."
    return None


def _event_problem(sub, event_id, now):
    event = Event.objects.select_for_update().filter(id=event_id, deleted_at__isnull=True).first()
    if event is None:
        return "Event not found."
    if not queries.event_belongs_to(event, sub.org_id):
        return "This event isn't organised by or for your campus."
    if event.end_datetime >= now:
        return "This event hasn't finished yet."
    if event.status not in queries.QUALIFYING_EVENT_STATUSES:
        return f"A {event.status} event can't be claimed."
    if queries.program_claimed("event_id", event_id, sub.id):
        return "Another submission already claims this event."
    return None


def _check_mument(sub, today, now):
    mument = sub.campus_mument
    if mument is None:
        return {"theme": REQUIRED}, []
    errors, member_errors = {}, []
    _require(errors, mument, ["theme", "start_date", "end_date", "project_count", "college_recognition"])
    if _live_ig_count(sub) == 0:
        errors["ig_ids"] = "Select at least one interest group."
    _check_dates(errors, mument.start_date, mument.end_date, today)
    if (
        mument.start_date and mument.end_date and "end_date" not in errors
        and mument.end_date < mument.start_date + datetime.timedelta(days=MUMENT_MIN_DAYS)
    ):
        errors["end_date"] = f"A Mument sprint runs at least {MUMENT_MIN_DAYS} days after start_date."

    links = list(
        CampusSubmissionUserLink.objects.filter(submission=sub, deleted_at__isnull=True).select_related("user")
    )
    user_types = {link.user_type for link in links}
    if UserType.CORE_TEAM not in user_types:
        member_errors.append("Add at least one CORE_TEAM member.")
    if UserType.PARTICIPANT not in user_types:
        member_errors.append("Add at least one PARTICIPANT.")
    if links:
        member_errors += _member_problems(sub.org_id, [link.user for link in links], "Mument members")
    return errors, member_errors


def _check_ip(sub, today, now):
    project = sub.impact_project
    if project is None:
        return {"ig_id": REQUIRED}, []
    errors, member_errors = {}, []
    _require(errors, project, ["problem_statement", "project_type", "work_summary", "beneficiaries",
                               "beneficiary_count"])

    team = list(ImpactProjectUserLink.objects.filter(project=project).select_related("user"))
    leading = {ImpactProjectUserLink.UserType.LEAD, ImpactProjectUserLink.UserType.CORE_TEAM}
    core = [link.user for link in team if link.user_type in leading]
    if not core:
        member_errors.append("Add at least one LEAD or CORE_TEAM member.")
    else:
        member_errors += _member_problems(sub.org_id, core, "Lead and core team members")
    suspended = [link.user.muid for link in team
                 if link.user_type not in leading and link.user.suspended_at is not None]
    if suspended:
        member_errors.append(f"Suspended users can't be contributors: {', '.join(suspended)}")
    return errors, member_errors


def _check_cvp(sub, today, now):
    if not sub.cvp_task_id:
        return {"cvp_task_id": "Select the CVP task this submission is for."}, []
    problem = _cvp_task_problem(sub, today)
    return ({"cvp_task_id": problem} if problem else {}), []


def _cvp_task_problem(sub, today):
    task = CampusCvpTask.objects.select_for_update().filter(id=sub.cvp_task_id, deleted_at__isnull=True).first()
    if task is None:
        return "CVP task not found."
    if task.status != CampusCvpTask.Status.ACTIVE:
        return "This CVP task isn't active."
    if today < task.start_date:
        return "This CVP task hasn't started yet."
    if today > task.end_date:
        return "This CVP task closed on its end date."
    if queries.cvp_claimed(task.id, sub.org_id, sub.id):
        return "Your campus already has another submission for this CVP task."
    return None


_CHECKS = {Type.LC: _check_lc, Type.MUMENT: _check_mument, Type.IP: _check_ip, Type.CVP: _check_cvp}


def check_submission(sub):
    errors = {}
    if _blank(sub.drive_url):
        errors["drive_url"] = REQUIRED
    # IP describes itself in work_summary; every other type needs the shared description.
    if sub.submission_type != Type.IP and _blank(sub.description):
        errors["description"] = REQUIRED
    details_errors, member_errors = _CHECKS[sub.submission_type](
        sub, DateTimeUtils.get_ist_today(), timezone.now(),
    )
    if details_errors:
        errors["details"] = details_errors
    if member_errors:
        errors["members"] = member_errors
    return errors
