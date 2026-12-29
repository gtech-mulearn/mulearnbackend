"""CVP task create / edit / delete. Every write is a CVP_TASK_MANAGE row in
system_action_log, in the same transaction."""
from django.db import transaction
from django.utils import timezone

from db.campus_submission import CampusCvpTask

from .. import audit, queries
from ..errors import SubmissionError

Status = CampusCvpTask.Status
FIELDS = ["title", "description", "deliverables", "start_date", "end_date", "status"]
# Allowed status moves. A task never goes back to DRAFT once it has been opened.
TRANSITIONS = {
    Status.DRAFT: {Status.ACTIVE},
    Status.ACTIVE: {Status.CLOSED},
    Status.CLOSED: {Status.ACTIVE},
}


def create_task(actor, data):
    with transaction.atomic():
        task = CampusCvpTask.objects.create(**data, created_by=actor, updated_by=actor)
        audit.log_cvp_task(actor, task, new={f: getattr(task, f) for f in FIELDS}, remarks="created")
    return task


def _lock(task_id):
    task = CampusCvpTask.objects.select_for_update().filter(id=task_id, deleted_at__isnull=True).first()
    if task is None:
        raise SubmissionError("CVP task not found.", 404)
    return task


def update_task(task_id, actor, data):
    with transaction.atomic():
        task = _lock(task_id)
        # The serializer checked the dates against an unlocked read; another edit
        # may have changed them since.
        if "start_date" in data or "end_date" in data:
            if data.get("end_date", task.end_date) < data.get("start_date", task.start_date):
                message = "Can't be before start_date."
                raise SubmissionError(f"end_date: {message}", errors={"end_date": [message]})
        new_status = data.get("status")
        if new_status and new_status != task.status and new_status not in TRANSITIONS[task.status]:
            raise SubmissionError(f"A {task.status} CVP task can't move to {new_status}.", 409)

        changed = {f: v for f, v in data.items() if getattr(task, f) != v}
        if not changed:
            return task
        old = {f: getattr(task, f) for f in changed}
        for field, value in changed.items():
            setattr(task, field, value)
        task.updated_by = actor
        task.save(update_fields=[*changed, "updated_by", "updated_at"])
        audit.log_cvp_task(actor, task, old=old, new=changed, remarks="updated")
    return task


def delete_task(task_id, actor):
    with transaction.atomic():
        task = _lock(task_id)
        # Submitted work (REVOKED included) keeps the task: it is part of that
        # submission's history. Drafts don't count; CAT and Admin can't see them.
        if queries.reviewer_submissions().filter(cvp_task=task).exists():
            raise SubmissionError("This CVP task has submissions, so it can't be deleted. Close it instead.", 409)
        task.deleted_at = timezone.now()
        task.deleted_by = actor
        task.updated_by = actor
        task.save(update_fields=["deleted_at", "deleted_by", "updated_by", "updated_at"])
        audit.log_cvp_task(actor, task, old={"deleted_at": None}, new={"deleted_at": task.deleted_at},
                           remarks="deleted")
