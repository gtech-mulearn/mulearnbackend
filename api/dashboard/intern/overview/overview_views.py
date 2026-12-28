from django.db.models import Min, Sum
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, OpenApiResponse

from utils.intern_permissions import current_membership, members_only
from utils.intern_task_karma import leave_spans, pending_karma, task_days_late
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.types import InternKarmaSource, InternTaskAppraisalStatus, RoleType
from utils.utils import CommonUtils
from db.intern import InternKarmaActivityLog, InternTask, UserInternTeamLink

from api.dashboard.intern.leaderboard.scoring import ranked_members

# Title shown in the activity feed for rows that have no task.
ACTIVITY_TITLES = {
    InternKarmaSource.DAILY_LOG.value: "Daily timesheet submitted",
    InternKarmaSource.MONTHLY_REVIEW.value: "Monthly review approved",
    InternKarmaSource.TASK_APPRAISED.value: "Task appraised",
    InternKarmaSource.TASK_VERIFIED.value: "Task verified",  # the task was deleted or reassigned
}


def _activity_title(log, user_id):
    """
    The task's title while the task is still assigned to this intern. If the
    task was deleted or moved to someone else, a fixed label, so the intern
    doesn't keep seeing a task that is no longer theirs.
    """
    if log.task and str(log.task.assigned_to_id) == str(user_id):
        return log.task.title
    return ACTIVITY_TITLES.get(log.source, log.hashtag)


class InternOverviewStatusAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.INTERN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "The intern's overview: current team (`guild` is deprecated: the team name), status, "
            "first join date, intern karma (sum of intern_karma_activity_log) and completed tasks. "
            "total_interns counts current team members."
        ),
        responses={200: OpenApiResponse(description="Intern status overview data.")},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        link = current_membership(user_id)
        if not link:
            return CustomResponse(general_message="Not an intern.").get_failure_response()

        total_intern_karma = (
            InternKarmaActivityLog.objects.filter(user_id=user_id)
            .aggregate(Sum('karma'))['karma__sum'] or 0
        )
        completed_tasks = InternTask.objects.filter(assigned_to_id=user_id, status='COMPLETED').count()
        first_joined = UserInternTeamLink.objects.filter(user_id=user_id).aggregate(first=Min('created_at'))['first']

        data = {
            "team": {"id": link.team.id, "name": link.team.name, "code": link.team.code},
            # Deprecated: the old guild field, now the team name. Kept for existing clients.
            "guild": link.team.name,
            "status": link.intern_status,
            "join_date": first_joined.date().isoformat() if first_joined else None,
            "total_intern_karma": total_intern_karma,
            "completed_tasks": completed_tasks,
            "total_interns": members_only(UserInternTeamLink.objects.all()).count(),
        }
        return CustomResponse(response=data).get_success_response()


class InternOverviewActivityAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.INTERN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "The intern's karma activity (Quest Log) from intern_karma_activity_log, newest first: "
            "verified tasks (the task's title and hashtag), daily timesheets and approved monthly "
            "reviews. Search matches the hashtag or the task title. `pending_appraisal` lists the tasks "
            "the Lead verified that still wait for an Appraiser, with about how much karma to expect."
        ),
        responses={200: OpenApiResponse(description="List of intern karma activity entries.")},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        logs = InternKarmaActivityLog.objects.filter(user_id=user_id).select_related('task').order_by('-created_at')

        paginated_queryset = CommonUtils.get_paginated_queryset(
            logs, request,
            ['hashtag', 'task__title'],
            {'created_at': 'created_at'}
        )

        data = [{
            "id": log.id,
            "task_title": _activity_title(log, user_id),
            "hashtag": log.hashtag,
            "source": log.source,
            "karma": log.karma,
            "created_at": log.created_at
        } for log in paginated_queryset.get("queryset")]
        
        # Not part of the pages: karma that is on its way but not credited yet.
        waiting = list(InternTask.objects.filter(
            assigned_to_id=user_id, appraisal_status=InternTaskAppraisalStatus.PENDING.value
        ).order_by('submitted_at', 'id'))
        spans = leave_spans([user_id]) if waiting else {}
        pending = [{
            "task_id": task.id,
            "task_title": task.title,
            "hashtag": task.hashtag,
            "pending_karma": pending_karma(task, task_days_late(task, spans)),
            "submitted_at": task.submitted_at,
        } for task in waiting]

        return CustomResponse(
            response={
                "pending_appraisal": pending,
                "data": data,
                "pagination": paginated_queryset.get("pagination")
            }
        ).get_success_response()


class InternOverviewLeaderboardTopAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.INTERN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description="The top 3 of the intern leaderboard (same ranking as intern/leaderboard/).",
        responses={200: OpenApiResponse(description="Top 3 intern leaderboard entries.")},
    )
    def get(self, request):
        top_three = [
            {key: row[key] for key in ("user_id", "full_name", "team", "guild", "karma", "rank")}
            for row in ranked_members()[:3]
        ]
        return CustomResponse(response=top_three).get_success_response()
