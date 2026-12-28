"""
Read-only karma fields shared by the intern's and the Lead's task serializers.

Pass context=task_context(page) when serializing more than one task: it reads the
leave and the appraisals of the whole page in two queries.
"""
from rest_framework import serializers

from db.intern import InternTaskAppraisal
from utils.intern_task_karma import leave_spans, pending_karma, task_days_late
from utils.intern_task_state import is_locked
from utils.types import InternAppraisalRecordStatus, InternTaskAppraisalStatus
from utils.utils import DateTimeUtils


def task_context(tasks):
    """Serializer context for a page of tasks."""
    tasks = list(tasks)
    approved = [
        task.id for task in tasks if task.appraisal_status == InternTaskAppraisalStatus.APPROVED.value
    ]
    appraisals = InternTaskAppraisal.objects.filter(
        task_id__in=approved, status=InternAppraisalRecordStatus.APPROVED.value
    ) if approved else []
    return {
        "leave_spans": leave_spans([task.assigned_to_id for task in tasks]) if tasks else {},
        "appraisals": {str(appraisal.task_id): appraisal for appraisal in appraisals},
    }


class TaskKarmaFields(serializers.Serializer):
    """Mixin: days_late, late_reason_required, is_locked, pending_karma and appraisal."""
    # Days the first submission was late, approved leave removed (0 if not submitted).
    days_late = serializers.SerializerMethodField()
    # True when submitting today would need late_reason.
    late_reason_required = serializers.SerializerMethodField()
    # True once submitted: deadline, complexity and acceptance criteria can't change.
    is_locked = serializers.SerializerMethodField()
    # About how much a verified task will earn; null unless it waits for an appraisal.
    pending_karma = serializers.SerializerMethodField()
    # What the Appraiser decided; null until the task is appraised.
    appraisal = serializers.SerializerMethodField()

    def _days(self, task, on=None):
        return task_days_late(task, self.context.get("leave_spans"), on=on)

    def get_days_late(self, task) -> int:
        return self._days(task) if task.submitted_at else 0

    def get_late_reason_required(self, task) -> bool:
        if task.submitted_at or is_locked(task):
            return False
        return self._days(task, on=DateTimeUtils.get_ist_today()) > 0

    def get_is_locked(self, task) -> bool:
        return is_locked(task)

    def get_pending_karma(self, task) -> int | None:
        if task.appraisal_status != InternTaskAppraisalStatus.PENDING.value:
            return None
        return pending_karma(task, self._days(task) if task.submitted_at else 0)

    def get_appraisal(self, task) -> dict | None:
        if task.appraisal_status != InternTaskAppraisalStatus.APPROVED.value:
            return None
        known = self.context.get("appraisals")
        if known is None:
            known = task_context([task])["appraisals"]
        row = known.get(str(task.id))
        if row is None:
            return None
        return {
            "complexity": row.complexity,
            "rating": row.rating,
            "days_late": row.days_late,
            "late_cut": row.late_cut,
            "karma": row.karma,
            "is_adjusted": row.is_adjusted,
            "adjustment_reason": row.adjustment_reason,
            "appraised_at": row.created_at,
        }


KARMA_FIELDS = ["days_late", "late_reason_required", "is_locked", "pending_karma", "appraisal"]
