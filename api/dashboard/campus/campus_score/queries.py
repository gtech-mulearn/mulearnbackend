"""Shared lookups for campus submissions, used by the list endpoints and submit.

"Active" submission: not deleted and not REVOKED. A circle meeting or event can
be claimed by one active submission only; a campus can have one active
submission per CVP task.

A DRAFT belongs to its campus's leads only: CAT and Admin endpoints read
submissions through reviewer_submissions(), which leaves drafts out, so a
draft is "not found" for them until it is submitted.
"""
from django.db.models import Count, Q
from django.utils import timezone

from db.campus_submission import CampusCvpTask, CampusSubmission
from db.events import Event
from db.learning_circle import CircleMeetingLog
from db.organization import UserOrganizationLink
from utils.utils import DateTimeUtils

Status = CampusSubmission.Status
Type = CampusSubmission.SubmissionType

EDITABLE_STATUSES = {Status.DRAFT, Status.CHANGES_REQUESTED, Status.REJECTED}
DELETABLE_STATUSES = {Status.DRAFT}
# Submit moves a submission to the status on the right.
SUBMIT_TRANSITIONS = {
    Status.DRAFT: Status.SUBMITTED,
    Status.CHANGES_REQUESTED: Status.RESUBMITTED,
    Status.REJECTED: Status.RESUBMITTED,
}
UNDER_REVIEW_OR_APPROVED = [Status.SUBMITTED, Status.RESUBMITTED, Status.APPROVED]
# Statuses CAT and Admin can see: everything once submitted.
REVIEWER_VISIBLE_STATUSES = [s for s in Status.values if s != Status.DRAFT]
# Submitted work that is still live (counted on CVP tasks).
LIVE_SUBMITTED_STATUSES = [s for s in REVIEWER_VISIBLE_STATUSES if s != Status.REVOKED]

# A workshop event counts once it has ended (end_datetime in the past) and is
# in one of these statuses.
QUALIFYING_EVENT_STATUSES = [Event.Status.COMPLETED, Event.Status.PUBLISHED, Event.Status.ONGOING]

# The type's own data, as a field on campus_submission.
DETAIL_FIELD = {
    Type.LC: "campus_program",
    Type.MUMENT: "campus_mument",
    Type.IP: "impact_project",
    Type.CVP: "cvp_task",
}


def get_own_submission(org, submission_id):
    """The campus's submission, or None if it's missing, deleted or another campus's."""
    return (
        CampusSubmission.objects
        .filter(id=submission_id, org=org, deleted_at__isnull=True)
        .select_related(*DETAIL_FIELD.values(), "reviewed_by", "created_by")
        .first()
    )


def detail_row(submission):
    """The type's own row (campus_program / campus_mument / impact_project /
    campus_cvp_task), or None when the draft has no link yet."""
    return getattr(submission, DETAIL_FIELD[submission.submission_type])


def active_submissions():
    return CampusSubmission.objects.filter(deleted_at__isnull=True).exclude(status=Status.REVOKED)


def reviewer_submissions():
    """Submissions CAT and Admin may see: not deleted and not DRAFT."""
    return CampusSubmission.objects.filter(deleted_at__isnull=True, status__in=REVIEWER_VISIBLE_STATUSES)


def program_claimed(field, value, exclude_submission_id):
    """True if another active submission links this meeting or event.
    `field` is "circle_meeting_id" or "event_id"."""
    return (
        active_submissions()
        .filter(**{f"campus_program__{field}": value}, campus_program__deleted_at__isnull=True)
        .exclude(id=exclude_submission_id)
        .exists()
    )


def cvp_claimed(task_id, org_id, exclude_submission_id):
    """True if the campus already has another active submission for this CVP task."""
    return (
        active_submissions()
        .filter(cvp_task_id=task_id, org_id=org_id)
        .exclude(id=exclude_submission_id)
        .exists()
    )


def campus_member_ids(org_id, user_ids=None):
    """Verified, non-alumni members of the campus (optionally among user_ids)."""
    links = UserOrganizationLink.objects.filter(org_id=org_id, verified=True).exclude(is_alumni=True)
    if user_ids is not None:
        links = links.filter(user_id__in=user_ids)
    return links.values_list("user_id", flat=True)


def reviewer_campus_ids(user_id):
    """Campuses a reviewer belongs to (any verified link, alumni included).
    Reviewers can't act on submissions from these campuses."""
    return set(
        UserOrganizationLink.objects.filter(user_id=user_id, verified=True).values_list("org_id", flat=True)
    )


def event_belongs_to(event, org_id):
    return org_id in (event.organiser_org_id, event.scope_org_id)


def _claimed_program_values(field):
    return (
        active_submissions()
        .filter(**{f"campus_program__{field}__isnull": False}, campus_program__deleted_at__isnull=True)
        .values(f"campus_program__{field}")
    )


def unclaimed_meetings(org):
    """Past campus circle meetings with a submitted report, not linked by an
    active submission. Annotated with the number of attendees who joined."""
    return (
        CircleMeetingLog.objects
        .filter(circle_id__org=org, meet_time__lt=timezone.now(), is_report_submitted=True)
        .exclude(id__in=_claimed_program_values("circle_meeting_id"))
        .select_related("circle_id")
        .annotate(attendee_count=Count(
            "circle_meeting_attendance_meet_id",
            filter=Q(circle_meeting_attendance_meet_id__is_joined=True),
        ))
        .order_by("-meet_time")
    )


def unclaimed_events(org):
    """Finished campus events not linked by an active submission."""
    return (
        Event.objects
        .filter(Q(organiser_org=org) | Q(scope_org=org))
        .filter(
            deleted_at__isnull=True,
            end_datetime__lt=timezone.now(),
            status__in=QUALIFYING_EVENT_STATUSES,
        )
        .exclude(id__in=_claimed_program_values("event_id"))
        .order_by("-end_datetime")
    )


def open_cvp_tasks(org):
    """CVP tasks the campus can still submit: ACTIVE, not past the end date, and
    the campus has no submission for it under review or approved."""
    taken = (
        active_submissions()
        .filter(org=org, cvp_task__isnull=False, status__in=UNDER_REVIEW_OR_APPROVED)
        .values("cvp_task_id")
    )
    return (
        CampusCvpTask.objects
        .filter(
            deleted_at__isnull=True,
            status=CampusCvpTask.Status.ACTIVE,
            end_date__gte=DateTimeUtils.get_ist_today(),
        )
        .exclude(id__in=taken)
        .order_by("end_date")
    )
