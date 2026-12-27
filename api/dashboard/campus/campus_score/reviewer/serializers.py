from rest_framework import serializers

from db.campus_submission import CampusSubmission, CampusSubmissionIgLink

from .. import audit, queries
from ..submission.serializers import _user_brief, submission_detail, timeline_entry

Type = CampusSubmission.SubmissionType


class ReviewActionSerializer(serializers.Serializer):
    """Body of approve / request-changes / reject / revoke. The note is
    required for all but approve (checked by the service)."""

    note = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)


def _org_brief(org):
    return {"id": org.id, "title": org.title, "code": org.code}


def queue_item(submission, reviewer_campus_ids):
    return {
        "id": submission.id,
        "submission_type": submission.submission_type,
        "title": submission.title,
        "status": submission.status,
        "is_resubmission": submission.status == CampusSubmission.Status.RESUBMITTED,
        "campus": _org_brief(submission.org),
        "created_by": _user_brief(submission.created_by),
        "submitted_at": submission.submitted_at,
        "updated_at": submission.updated_at,
        "can_review": submission.org_id not in reviewer_campus_ids,
    }


def _dates_and_igs(submission):
    """(start, end, ig ids) of an LC or Mument submission, for overlap checks."""
    row = queries.detail_row(submission)
    if row is None or submission.submission_type not in (Type.LC, Type.MUMENT):
        return None, None, set()
    igs = set(
        CampusSubmissionIgLink.objects.filter(submission=submission, deleted_at__isnull=True)
        .values_list("ig_id", flat=True)
    )
    return row.start_date, row.end_date, igs


def duplicate_warnings(submission):
    """Other submitted, non-revoked submissions from the same campus and type
    that may be the same work: same title, or (LC / Mument) overlapping dates
    and a shared IG. Drafts are left out (reviewers can't see them).
    Warnings only; they block nothing."""
    others = (
        queries.reviewer_submissions()
        .filter(status__in=queries.LIVE_SUBMITTED_STATUSES)
        .filter(org_id=submission.org_id, submission_type=submission.submission_type)
        .exclude(id=submission.id)
    )
    warnings = {}
    for other in others.filter(title__iexact=submission.title.strip()):
        warnings[other.id] = {"id": other.id, "title": other.title, "status": other.status, "reason": "SAME_TITLE"}

    start, end, igs = _dates_and_igs(submission)
    if start and end and igs:
        detail = "campus_program" if submission.submission_type == Type.LC else "campus_mument"
        overlapping = others.filter(**{
            f"{detail}__start_date__lte": end,
            f"{detail}__end_date__gte": start,
        }).filter(
            campus_submission_ig_link_submission__ig_id__in=igs,
            campus_submission_ig_link_submission__deleted_at__isnull=True,
        ).distinct()
        for other in overlapping:
            warnings.setdefault(
                other.id,
                {"id": other.id, "title": other.title, "status": other.status, "reason": "OVERLAPPING_DATES_SAME_IG"},
            )
    return list(warnings.values())


def review_detail(submission, allowed, can_review):
    data = submission_detail(submission)
    data["allowed_actions"] = allowed
    data["can_review"] = can_review
    data["campus"] = _org_brief(submission.org)
    data["timeline"] = [timeline_entry(row) for row in audit.submission_history(submission.id)]
    data["duplicate_warnings"] = duplicate_warnings(submission)
    return data


def log_row(action_log):
    return {
        "id": action_log.id,
        "action_type": action_log.action_type,
        "entity_name": action_log.entity_name,
        "entity_id": action_log.entity_id,
        "old_data": action_log.old_data,
        "new_data": action_log.new_data,
        "remarks": action_log.remarks,
        "actor": _user_brief(action_log.actor_user),
        "created_at": action_log.created_at,
    }
