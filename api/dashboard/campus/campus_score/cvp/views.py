"""CVP task management for CAT and Admin. Every task is open to every campus;
a campus's progress on a task is its submission's status."""
from django.db.models import Count, Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.views import APIView

from db.campus_submission import CampusCvpTask, CampusSubmission
from db.user import User
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.utils import CommonUtils

from .. import queries
from ..errors import SubmissionError, error_response, failure, not_found
from ..permissions import CVP_MANAGER_ROLES
from . import services
from .serializers import CvpTaskWriteSerializer, task_data

TAGS = ["Dashboard - Campus Score CVP"]
SUBMISSIONS = "campus_submission_cvp_task"
SORT_FIELDS = {"end_date": "end_date", "start_date": "start_date", "created_at": "created_at"}


def _actor(request):
    return User.objects.get(id=JWTUtils.fetch_user_id(request))


def _with_counts(queryset):
    # Submitted, non-revoked work only: drafts are hidden from CAT and Admin.
    live = Q(**{
        f"{SUBMISSIONS}__deleted_at__isnull": True,
        f"{SUBMISSIONS}__status__in": queries.LIVE_SUBMITTED_STATUSES,
    })
    return queryset.annotate(
        submission_count=Count(SUBMISSIONS, filter=live, distinct=True),
        approved_campus_count=Count(
            f"{SUBMISSIONS}__org",
            filter=live & Q(**{f"{SUBMISSIONS}__status": CampusSubmission.Status.APPROVED}),
            distinct=True,
        ),
    )


def _counts(task):
    return {"submission_count": task.submission_count, "approved_campus_count": task.approved_campus_count}


class CvpTaskListCreateAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(CVP_MANAGER_ROLES)
    @extend_schema(
        tags=TAGS,
        description="CVP tasks with their active submission count and approved campus count.",
        parameters=[
            OpenApiParameter("status", str, description="DRAFT, ACTIVE or CLOSED"),
            OpenApiParameter("search", str, description="Matches title"),
            OpenApiParameter("sortBy", str, description="end_date, start_date or created_at"),
            OpenApiParameter("pageIndex", int),
            OpenApiParameter("perPage", int),
        ],
    )
    def get(self, request):
        queryset = CampusCvpTask.objects.filter(deleted_at__isnull=True)
        if status := request.query_params.get("status"):
            if status not in CampusCvpTask.Status.values:
                return failure("Invalid status.")
            queryset = queryset.filter(status=status)
        queryset = _with_counts(queryset).order_by("-created_at", "-pk")
        paginated = CommonUtils.get_paginated_queryset(queryset, request, ["title"], SORT_FIELDS)
        data = [task_data(task, _counts(task)) for task in paginated["queryset"]]
        return CustomResponse().paginated_response(data=data, pagination=paginated["pagination"])

    @role_required(CVP_MANAGER_ROLES)
    @extend_schema(
        tags=TAGS, request=CvpTaskWriteSerializer,
        description="Create a CVP task. status defaults to DRAFT; set ACTIVE to open it to every campus.",
    )
    def post(self, request):
        serializer = CvpTaskWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()
        task = services.create_task(_actor(request), serializer.validated_data)
        return CustomResponse(general_message="CVP task created.", response=task_data(task)).get_success_response()


class CvpTaskDetailAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(CVP_MANAGER_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "A CVP task with each campus that has submitted for it, and the submission's status "
            "(REVOKED included, drafts left out). The counts leave out REVOKED."
        ),
    )
    def get(self, request, task_id):
        task = _with_counts(CampusCvpTask.objects.filter(id=task_id, deleted_at__isnull=True)).first()
        if task is None:
            return not_found("CVP task")
        submissions = (
            queries.reviewer_submissions().filter(cvp_task=task)
            .select_related("org").order_by("org__title", "-updated_at")
        )
        campuses = [
            {
                "campus": {"id": sub.org.id, "title": sub.org.title, "code": sub.org.code},
                "submission_id": sub.id,
                "status": sub.status,
                "updated_at": sub.updated_at,
            }
            for sub in submissions
        ]
        return CustomResponse(
            response=task_data(task, {**_counts(task), "campuses": campuses}),
        ).get_success_response()

    @role_required(CVP_MANAGER_ROLES)
    @extend_schema(
        tags=TAGS, request=CvpTaskWriteSerializer,
        description=(
            "Edit a CVP task; every field optional. Status moves: DRAFT -> ACTIVE, "
            "ACTIVE -> CLOSED, CLOSED -> ACTIVE (409 otherwise)."
        ),
    )
    def patch(self, request, task_id):
        task = CampusCvpTask.objects.filter(id=task_id, deleted_at__isnull=True).first()
        if task is None:
            return not_found("CVP task")
        serializer = CvpTaskWriteSerializer(data=request.data, partial=True, context={"task": task})
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()
        try:
            task = services.update_task(task_id, _actor(request), serializer.validated_data)
        except SubmissionError as e:
            return error_response(e)
        return CustomResponse(general_message="CVP task updated.", response=task_data(task)).get_success_response()

    @role_required(CVP_MANAGER_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Soft-delete a CVP task with no submitted submissions, REVOKED included (409 otherwise). "
            "Drafts don't block it; their lead gets 'CVP task not found' on submit."
        ),
    )
    def delete(self, request, task_id):
        try:
            services.delete_task(task_id, _actor(request))
        except SubmissionError as e:
            return error_response(e)
        return CustomResponse(general_message="CVP task deleted.").get_success_response()
