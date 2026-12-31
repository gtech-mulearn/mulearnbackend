"""Checks used by existing delete paths (learning circles, meetings, events,
impact projects) so they refuse with 409 instead of breaking campus submissions.

- Meetings and circles: campus_program.circle_meeting_id is a PROTECT foreign
  key, so a hard delete of a linked meeting fails in the database. Any
  campus_program row still pointing at it blocks the delete (a deleted LC draft
  releases its meeting, so it never blocks).
- Events are only soft-deleted (cancelled), which the database allows; it's
  refused while an active submission (not deleted, not REVOKED) claims the event.
- Impact projects: campus_submission.impact_project_id is SET NULL, so deleting
  the project would silently empty the submission; any live submission blocks it.
- Interest groups: refused while a live submission uses the IG or a project in it.
"""
from django.db.models import ProtectedError

from utils.response import CustomResponse

from db.campus_submission import CampusProgram, CampusSubmission, CampusSubmissionIgLink

from . import queries

CONFLICT = 409


def meeting_linked(meeting_id):
    return CampusProgram.objects.filter(circle_meeting_id=meeting_id).exists()


def circle_linked(circle_id):
    # CircleMeetingLog's FK to the circle is the field named `circle_id`.
    return CampusProgram.objects.filter(circle_meeting__circle_id=circle_id).exists()


def event_claimed(event_id):
    return queries.active_submissions().filter(
        campus_program__event_id=event_id, campus_program__deleted_at__isnull=True,
    ).exists()


def impact_project_linked(project_id):
    return CampusSubmission.objects.filter(impact_project_id=project_id, deleted_at__isnull=True).exists()


def ig_linked(ig_id):
    """Deleting an IG cascades to its impact projects, which would empty their
    submissions, and the IG links of LC and Mument submissions are PROTECT."""
    return (
        CampusSubmission.objects.filter(impact_project__ig_id=ig_id, deleted_at__isnull=True).exists()
        or CampusSubmissionIgLink.objects.filter(ig_id=ig_id, deleted_at__isnull=True).exists()
    )


def drop_deleted_ig_links(ig_id):
    """Soft-deleted IG links hold no data but still block the IG's delete."""
    CampusSubmissionIgLink.objects.filter(ig_id=ig_id, deleted_at__isnull=False).delete()


def delete_or_conflict(instance, message):
    """Delete, or return a 409 when a PROTECT foreign key (campus submissions
    use them) blocks it. Nothing is deleted then. Returns None on success."""
    try:
        instance.delete()
    except ProtectedError:
        return conflict(message)
    return None


def conflict(message):
    return CustomResponse(general_message=message).get_failure_response(
        status_code=CONFLICT, http_status_code=CONFLICT,
    )
