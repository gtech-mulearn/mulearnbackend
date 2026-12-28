import datetime
from collections import defaultdict

from django.db.models import Count, Sum
from rest_framework import serializers

from api.dashboard.intern.tasks.karma_fields import KARMA_FIELDS, TaskKarmaFields, task_context
from db.intern import InternTask, InternTaskAppraisal
from utils.intern_permissions import team_ref, user_ref
from utils.intern_task_appraisal import PENDING, appraiser_ids, blocked_reason, flags
from utils.intern_task_karma import (
    appraise_by, ist_date, ist_midnight, week_of, week_range,
)
from utils.types import InternAppraisalRecordStatus
from utils.utils import DateTimeUtils


def queue_context(tasks, user_id, can_appraise):
    """Everything a page of the queue needs, in a fixed number of queries."""
    tasks = list(tasks)
    people = {task.assigned_to_id for task in tasks}
    totals = defaultdict(lambda: {"appraised_tasks": 0, "karma": 0, "pending_tasks": 0})
    if tasks:
        for person, year, month, week, count, karma in (
            InternTaskAppraisal.objects.filter(
                user_id__in=people, status=InternAppraisalRecordStatus.APPROVED.value,
                period_year__in={ist_date(task.submitted_at).year for task in tasks},
            ).values_list("user_id", "period_year", "period_month", "period_week")
            .annotate(Count("id"), Sum("karma"))
        ):
            totals[(str(person), (year, month, week))].update(appraised_tasks=count, karma=karma)
        for person, submitted_at in InternTask.objects.filter(
            assigned_to_id__in=people, appraisal_status=PENDING
        ).values_list("assigned_to_id", "submitted_at"):
            totals[(str(person), week_of(ist_date(submitted_at)))]["pending_tasks"] += 1
    return {
        **task_context(tasks),
        "week_totals": totals,
        "appraisers": appraiser_ids(),
        "user_id": str(user_id),
        "can_appraise": can_appraise,
        "today": DateTimeUtils.get_ist_today(),
    }


class InternAppraisalTaskSerializer(TaskKarmaFields, serializers.ModelSerializer):
    """A task in the appraisal queue. Needs context=queue_context(...)."""
    intern = serializers.SerializerMethodField()
    team = serializers.SerializerMethodField()
    verified_by = serializers.SerializerMethodField()
    week = serializers.SerializerMethodField()
    # COMPLEXITY_OVERRIDDEN, LATE, NO_QUESTIONNAIRE, LEAD_RATING_NOT_GOOD.
    flags = serializers.SerializerMethodField()
    # The intern's whole week, for information: many small tasks can hide one big one.
    week_total = serializers.SerializerMethodField()
    days_waiting = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    can_appraise = serializers.SerializerMethodField()
    blocked_reason = serializers.SerializerMethodField()
    # True when no current Appraiser may appraise this task.
    needs_another_appraiser = serializers.SerializerMethodField()

    class Meta:
        model = InternTask
        fields = [
            "id", "title", "description", "category", "hashtag", "acceptance_criteria",
            "intern", "team", "verified_by", "status", "output_link",
            "deadline", "original_deadline", "submitted_at",
            "complexity", "complexity_answers", "complexity_score", "suggested_complexity",
            "complexity_override_reason", "questionnaire_version",
            "late_reason", "late_reason_status", "lead_suggested_rating", "lead_comment",
            "appraisal_status", "appraisal_note", "karma_awarded",
            "week", "flags", "week_total", "days_waiting", "is_overdue",
            "can_appraise", "blocked_reason", "needs_another_appraiser", *KARMA_FIELDS,
        ]
        read_only_fields = fields

    def _week(self, task):
        return week_of(ist_date(task.submitted_at))

    def _is_pending(self, task):
        return task.appraisal_status == PENDING

    def get_intern(self, task):
        return user_ref(task.assigned_to)

    def get_team(self, task):
        return team_ref(task.team)

    def get_verified_by(self, task):
        return user_ref(task.verified_by)

    def get_week(self, task):
        year, month, week = self._week(task)
        start, end = week_range(year, month, week)
        return {
            "year": year, "month": month, "week": week, "start": start.isoformat(),
            "end": end.isoformat(), "appraise_by": appraise_by(year, month, week).isoformat(),
        }

    def get_flags(self, task):
        return flags(task, self.get_days_late(task))

    def get_week_total(self, task):
        return self.context["week_totals"][(str(task.assigned_to_id), self._week(task))]

    def get_days_waiting(self, task):
        """Days since the submission; null once appraised."""
        return (self.context["today"] - ist_date(task.submitted_at)).days if self._is_pending(task) else None

    def get_is_overdue(self, task):
        return self._is_pending(task) and self.context["today"] > appraise_by(*self._week(task))

    def get_blocked_reason(self, task):
        if not self._is_pending(task) or not self.context["can_appraise"]:
            return None
        return blocked_reason(task, self.context["user_id"])

    def get_can_appraise(self, task):
        return self._is_pending(task) and self.context["can_appraise"] and self.get_blocked_reason(task) is None

    def get_needs_another_appraiser(self, task):
        if not self._is_pending(task):
            return False
        return not self.context["appraisers"] - {str(task.assigned_to_id), str(task.verified_by_id)}


def week_bounds(year, month=None, week=None):
    """(first moment, moment after the last) of a year, month or week; None if there is no such week."""
    if month is None:
        return ist_midnight(datetime.date(year, 1, 1)), ist_midnight(datetime.date(year + 1, 1, 1))
    if week is None:
        following = datetime.date(year + month // 12, month % 12 + 1, 1)
        return ist_midnight(datetime.date(year, month, 1)), ist_midnight(following)
    span = week_range(year, month, week)
    if span is None:
        return None
    return ist_midnight(span[0]), ist_midnight(span[1] + datetime.timedelta(days=1))
