"""system_action_log rows for campus score actions.

There is no separate campus log: system_action_log is the full history.
Submission rows use entity_name 'campus_submission' and entity_id = its id,
with the status in old_data / new_data and the note in remarks. CVP task rows
use entity_name 'campus_cvp_task'. The timeline and logs endpoints read them back.
"""
import datetime
import uuid

from db.mentor import SystemActionLog

ActionType = SystemActionLog.ActionType
SUBMISSION_ENTITY = "campus_submission"
CVP_TASK_ENTITY = "campus_cvp_task"
CAMPUS_ENTITIES = [SUBMISSION_ENTITY, CVP_TASK_ENTITY]
CAMPUS_ACTIONS = [
    ActionType.CAMPUS_SUB_SUBMIT,
    ActionType.CAMPUS_SUB_REVIEW,
    ActionType.CAMPUS_POINTS_REVERSE,
    ActionType.CVP_TASK_MANAGE,
]
# Actions shown on a submission's timeline.
TIMELINE_ACTIONS = [
    ActionType.CAMPUS_SUB_SUBMIT,
    ActionType.CAMPUS_SUB_REVIEW,
    ActionType.CAMPUS_POINTS_REVERSE,
]


def json_value(value):
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def log_submission_status(actor, submission, action_type, old_status, new_status, note=None):
    """One status change of a submission (submit, review or revoke)."""
    return SystemActionLog.objects.create(
        action_type=action_type,
        actor_user=actor,
        entity_name=SUBMISSION_ENTITY,
        entity_id=submission.id,
        old_data={"status": old_status},
        new_data={"status": new_status},
        remarks=note,
    )


def log_cvp_task(actor, task, old=None, new=None, remarks=None):
    """A CVP task create / edit / delete. old / new hold the changed fields."""
    return SystemActionLog.objects.create(
        action_type=ActionType.CVP_TASK_MANAGE,
        actor_user=actor,
        entity_name=CVP_TASK_ENTITY,
        entity_id=task.id,
        old_data={k: json_value(v) for k, v in old.items()} if old else None,
        new_data={k: json_value(v) for k, v in new.items()} if new else None,
        remarks=remarks,
    )


def submission_history(submission_id):
    return (
        SystemActionLog.objects
        .filter(entity_name=SUBMISSION_ENTITY, entity_id=submission_id, action_type__in=TIMELINE_ACTIONS)
        .select_related("actor_user")
        .order_by("created_at")
    )
