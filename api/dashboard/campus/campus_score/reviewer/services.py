"""Review actions: approve, request changes, reject and revoke.

Each runs in one transaction: lock the submission, check its status and the
reviewer, write the ledger row (approve / revoke), the status, the
system_action_log row and the lead's notification. Approve and revoke clear the
campus leaderboard cache after commit.
"""
from django.db import transaction
from django.utils import timezone

from api.notification.types import NotificationType
from db.campus_submission import CampusCvpTask, CampusPointsLedger, CampusSubmission

from .. import audit, queries
from ..cache import clear_leaderboard_cache_on_commit
from ..errors import SubmissionError
from ..notify import notify_campus_lead

Status = CampusSubmission.Status
EntryType = CampusPointsLedger.EntryType

APPROVE = "approve"
REQUEST_CHANGES = "request_changes"
REJECT = "reject"
REVOKE = "revoke"

ACTION_LABELS = {
    APPROVE: "approved",
    REQUEST_CHANGES: "sent back for changes",
    REJECT: "rejected",
    REVOKE: "revoked",
}

UNDER_REVIEW = {Status.SUBMITTED, Status.RESUBMITTED}
# action: (allowed from, new status, note required, action type, notification)
ACTIONS = {
    APPROVE: (UNDER_REVIEW, Status.APPROVED, False,
              audit.ActionType.CAMPUS_SUB_REVIEW, NotificationType.CAMPUS_SUBMISSION_APPROVED),
    REQUEST_CHANGES: (UNDER_REVIEW, Status.CHANGES_REQUESTED, True,
                      audit.ActionType.CAMPUS_SUB_REVIEW, NotificationType.CAMPUS_SUBMISSION_CHANGES_REQUESTED),
    REJECT: (UNDER_REVIEW, Status.REJECTED, True,
             audit.ActionType.CAMPUS_SUB_REVIEW, NotificationType.CAMPUS_SUBMISSION_REJECTED),
    REVOKE: ({Status.APPROVED}, Status.REVOKED, True,
             audit.ActionType.CAMPUS_POINTS_REVERSE, NotificationType.CAMPUS_SUBMISSION_REVOKED),
}


def allowed_actions(submission, can_review, can_revoke):
    status = submission.status
    under_review = can_review and status in UNDER_REVIEW
    return {
        APPROVE: under_review,
        REQUEST_CHANGES: under_review,
        REJECT: under_review,
        REVOKE: can_review and can_revoke and status == Status.APPROVED,
    }


def review_submission(submission_id, actor, action, note=None):
    allowed_from, new_status, note_required, action_type, notif_type = ACTIONS[action]
    note = (note or "").strip() or None
    if note_required and not note:
        raise SubmissionError("A note is required.", 400, {"note": "This field is required."})

    with transaction.atomic():
        # A DRAFT is invisible to reviewers, so it is "not found" here.
        sub = queries.reviewer_submissions().select_for_update().filter(id=submission_id).first()
        if sub is None:
            raise SubmissionError("Submission not found.", 404)
        if sub.org_id in queries.reviewer_campus_ids(actor.id):
            raise SubmissionError("You can't review a submission from your own campus.", 403)
        if sub.status not in allowed_from:
            raise SubmissionError(f"A {sub.status} submission can't be {ACTION_LABELS[action]}.", 409)

        points = awarded_at = None
        if action == APPROVE:
            points, awarded_at = _award(sub, actor, note)
        elif action == REVOKE:
            points, awarded_at = _reverse(sub, actor, note)

        old_status = sub.status
        sub.status = new_status
        sub.reviewed_by = actor
        sub.reviewed_at = timezone.now()
        sub.review_note = note
        sub.updated_by = actor
        sub.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note", "updated_by", "updated_at"])

        log = audit.log_submission_status(actor, sub, action_type, old_status, new_status, note)
        context = {"note": note or ""}
        if points is not None:
            context["points"] = abs(points)
        # on_commit callbacks run in the order queued: clear the cache before
        # anything else that could fail.
        if action in (APPROVE, REVOKE):
            clear_leaderboard_cache_on_commit(awarded_at)
        notify_campus_lead(sub, notif_type, actor, occurrence=log.id, **context)
    return sub


def _award(sub, actor, note):
    if sub.submission_type == CampusSubmission.SubmissionType.CVP and sub.cvp_task_id:
        # Lock the task so two approvals for the same campus and task can't both pass.
        CampusCvpTask.objects.select_for_update().filter(id=sub.cvp_task_id).first()
        already = (
            CampusSubmission.objects
            .filter(cvp_task_id=sub.cvp_task_id, org_id=sub.org_id, status=Status.APPROVED, deleted_at__isnull=True)
            .exclude(id=sub.id).exists()
        )
        if already:
            raise SubmissionError("This campus already has an approved submission for this CVP task.", 409)

    points = CampusSubmission.POINTS[sub.submission_type]
    # The UNIQUE (submission_id, entry_type) key also blocks a double award.
    entry = CampusPointsLedger.objects.create(
        org_id=sub.org_id,
        submission=sub,
        submission_type=sub.submission_type,
        entry_type=EntryType.AWARD,
        points=points,
        formula_version=CampusSubmission.FORMULA_VERSION,
        remarks=note,
        created_by=actor,
    )
    return points, entry.created_at


def _reverse(sub, actor, note):
    award = CampusPointsLedger.objects.filter(submission=sub, entry_type=EntryType.AWARD).first()
    points = -(award.points if award else CampusSubmission.POINTS[sub.submission_type])
    CampusPointsLedger.objects.create(
        org_id=sub.org_id,
        submission=sub,
        submission_type=sub.submission_type,
        entry_type=EntryType.REVERSAL,
        points=points,
        formula_version=award.formula_version if award else CampusSubmission.FORMULA_VERSION,
        remarks=note,
        created_by=actor,
    )
    return points, award.created_at if award else None
