from datetime import datetime, time, timezone
import json
import uuid

from django.db import IntegrityError, transaction
from django.http import QueryDict
from django.utils.dateparse import parse_date, parse_datetime
from drf_spectacular.openapi import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers as s
from rest_framework import status
from rest_framework.views import APIView

from db.mentor import SystemActionLog
from db.skill import TaskSkillLink
from db.task import InterestGroup, TaskList
from db.user import User
from utils.permission import CustomizePermission, JWTUtils
from utils.response import CustomResponse
from utils.task_verification import (
    build_task_snapshot,
    get_user_cluster_lead_categories,
    get_user_ig_lead_codes,
    get_user_ig_lead_igs,
    ig_lead_task_filter_q,
    is_admin_user,
    is_ig_lead_for_ig,
    is_ig_lead_submitted_task,
    log_task_action,
    notify_cluster_leads_for_task,
)
from utils.types import InterestGroupStatus
from utils.utils import CommonUtils, DateTimeUtils

from .task_serializers import (
    IGTaskAuditLogSerializer,
    IGTaskCreateSerializer,
    IGTaskSerializer,
    IGTaskUpdateSerializer,
)

VALID_APPROVAL_STATUSES = {choice[0] for choice in TaskList.APPROVAL_STATUS_CHOICES}

LOCKED_IG_TASK_FIELDS = {
    "id",
    "created_at",
    "updated_at",
    "usage_count",
    "variable_karma",
    "bonus_karma",
    "bonus_time",
    "active",
    "approval_status",
    "rejection_reason",
    "reviewed_by_admin",
    "reviewed_by_admin_id",
    "reviewed_at",
    "requested_by",
    "requested_by_id",
    "requested_at",
    "created_by",
    "created_by_id",
    "updated_by",
    "updated_by_id",
    "is_deleted",
    "deleted_by",
    "deleted_by_id",
    "deleted_at",
    "submitted_by_company",
    "submitted_by_company_id",
    "org",
    "org_id",
    "event",
    "event_id",
    "event_fk",
    "event_fk_id",
}


def _reject_locked_fields(payload: dict):
    """Explicitly reject Admin-only and server-managed fields supplied by IG Leads."""
    present = sorted(LOCKED_IG_TASK_FIELDS.intersection(payload.keys()))
    if not present:
        return None
    errors = {field: ["This field cannot be set by IG Leads."] for field in present}
    return CustomResponse(message=errors).get_failure_response()


def _is_ig_lead_editable_task(task: TaskList) -> bool:
    """True only when `task` belongs to the IG Lead submission flow (never Company, Mentor, Event, or Platform tasks)."""
    return is_ig_lead_submitted_task(task)


def _sync_task_skills(task_id: str, skill_ids: list[str], user_id: str):
    TaskSkillLink.objects.filter(task_id=task_id).delete()
    for skill_id in skill_ids:
        TaskSkillLink.objects.create(
            id=str(uuid.uuid4()),
            task_id=task_id,
            skill_id=skill_id,
            created_by_id=user_id,
        )


def _normalize_task_payload(request_data):
    """Return `(mutable_dict, has_skill_ids, skill_ids, error_response)` from JSON/QueryDict."""
    if isinstance(request_data, QueryDict):
        normalized = {}
        for key in request_data.keys():
            if key == "skill_ids":
                values = request_data.getlist("skill_ids")
                if len(values) == 1 and isinstance(values[0], str) and values[0].lstrip().startswith("["):
                    normalized[key] = values[0]
                else:
                    normalized[key] = values
            else:
                normalized[key] = request_data.get(key)
    elif isinstance(request_data, dict):
        normalized = dict(request_data)
    else:
        return None, False, None, CustomResponse(
            general_message="Request body must be a JSON object."
        ).get_failure_response()

    has_skill_ids = "skill_ids" in normalized
    skill_ids = normalized.pop("skill_ids", None)
    if isinstance(skill_ids, str):
        try:
            skill_ids = json.loads(skill_ids)
        except (json.JSONDecodeError, TypeError):
            pass
    return normalized, has_skill_ids, skill_ids, None


def _parse_filter_dt(value: str, is_end: bool = False):
    """Parse an ISO-8601 datetime or date string into a timezone-aware UTC datetime."""
    cleaned = value.strip()
    try:
        d = parse_date(cleaned)
        if d is not None:
            return datetime.combine(d, time.max if is_end else time.min, tzinfo=timezone.utc)
        dt = parse_datetime(cleaned)
    except ValueError:
        return None
    if dt is not None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    return None


def _base_ig_task_queryset():
    return TaskList.objects.select_related(
        "channel",
        "type",
        "level",
        "ig",
        "org",
        "requested_by",
        "reviewed_by_admin",
        "created_by",
        "updated_by",
    ).prefetch_related("skill_links__skill")


class IGTaskListCreateAPI(APIView):
    """
    GET  /api/v1/dashboard/ig/tasks/ — list tasks for IGs the caller leads
    POST /api/v1/dashboard/ig/tasks/ — create a new inactive IG task for verification
    """

    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=["Dashboard - Ig"],
        description="List non-deleted tasks belonging to Interest Groups assigned to the IG Lead.",
        parameters=[
            OpenApiParameter("approval_status", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("ig_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("cluster", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("level_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("type_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("channel_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("active", OpenApiTypes.BOOL, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("created_by", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
        ],
        responses={200: IGTaskSerializer(many=True)},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        led_ig_ids = list(get_user_ig_lead_igs(user_id).values_list("id", flat=True))
        if not led_ig_ids and not get_user_ig_lead_codes(user_id):
            return CustomResponse(
                general_message="You do not have permission to access IG tasks."
            ).get_unauthorized_response()

        ig_id = request.query_params.get("ig_id")
        if ig_id and ig_id not in led_ig_ids:
            return CustomResponse(
                general_message="You do not have permission to access tasks for this Interest Group."
            ).get_unauthorized_response()

        queryset = (
            _base_ig_task_queryset()
            .filter(is_deleted=False, ig_id__in=led_ig_ids)
            .filter(ig_lead_task_filter_q())
        )

        if ig_id:
            queryset = queryset.filter(ig_id=ig_id)

        approval_status = request.query_params.get("approval_status")
        if approval_status:
            if approval_status not in VALID_APPROVAL_STATUSES:
                return CustomResponse(
                    general_message=f"Invalid approval_status. Allowed: {', '.join(sorted(VALID_APPROVAL_STATUSES))}."
                ).get_failure_response()
            queryset = queryset.filter(approval_status=approval_status)

        if cluster := request.query_params.get("cluster"):
            queryset = queryset.filter(ig__category__iexact=cluster.strip())
        if level_id := request.query_params.get("level_id"):
            queryset = queryset.filter(level_id=level_id)
        if type_id := request.query_params.get("type_id"):
            queryset = queryset.filter(type_id=type_id)
        if channel_id := request.query_params.get("channel_id"):
            queryset = queryset.filter(channel_id=channel_id)
        if created_by := request.query_params.get("created_by"):
            queryset = queryset.filter(created_by_id=created_by)

        active_param = request.query_params.get("active")
        if active_param is not None and active_param != "":
            normalized = active_param.strip().lower()
            if normalized in ("true", "1"):
                queryset = queryset.filter(active=True)
            elif normalized in ("false", "0"):
                queryset = queryset.filter(active=False)
            else:
                return CustomResponse(
                    general_message="Invalid active filter. Use 'true' or 'false'."
                ).get_failure_response()

        queryset = queryset.order_by("-created_at", "-pk")

        paginated = CommonUtils.get_paginated_queryset(
            queryset,
            request,
            search_fields=[
                "hashtag",
                "title",
                "description",
                "karma",
                "ig__name",
                "type__title",
                "approval_status",
            ],
            sort_fields={
                "hashtag": "hashtag",
                "title": "title",
                "karma": "karma",
                "ig": "ig__name",
                "type": "type__title",
                "approval_status": "approval_status",
                "created_at": "created_at",
                "updated_at": "updated_at",
            },
        )

        data = IGTaskSerializer(paginated.get("queryset"), many=True).data
        return CustomResponse().paginated_response(
            data=data,
            pagination=paginated.get("pagination"),
        )

    @extend_schema(
        tags=["Dashboard - Ig"],
        description=(
            "Create a new task for an Interest Group assigned to the IG Lead. "
            "New tasks are saved inactive (active=False, approval_status='pending') "
            "until verified by an Admin or the corresponding Cluster IG Lead."
        ),
        request=IGTaskCreateSerializer,
        responses={
            200: inline_serializer(
                "IGTaskCreateResponse",
                fields={
                    "id": s.CharField(),
                    "hashtag": s.CharField(),
                    "title": s.CharField(),
                    "approval_status": s.CharField(),
                    "active": s.BooleanField(),
                    "ig_id": s.CharField(),
                    "requested_by": s.CharField(allow_null=True),
                    "requested_at": s.CharField(allow_null=True),
                    "created_by": s.CharField(allow_null=True),
                    "created_at": s.CharField(),
                    "updated_by": s.CharField(allow_null=True),
                    "updated_at": s.CharField(),
                },
            )
        },
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        if not get_user_ig_lead_codes(user_id):
            return CustomResponse(
                general_message="You are not authorized as an IG Lead for this Interest Group."
            ).get_unauthorized_response()

        actor_user = User.every.filter(id=user_id).first()
        if not actor_user:
            return CustomResponse(general_message="User not found.").get_failure_response(
                status_code=404, http_status_code=status.HTTP_404_NOT_FOUND
            )

        mutable_data, has_skill_ids, skill_ids, payload_error = _normalize_task_payload(request.data)
        if payload_error:
            return payload_error
        if error := _reject_locked_fields(mutable_data):
            return error
        if has_skill_ids:
            mutable_data["skill_ids"] = skill_ids

        # Authorize against the requested IG before serializer validation errors leak/run.
        target_ig_id = mutable_data.get("ig")
        if target_ig_id:
            target_ig = InterestGroup.objects.filter(id=target_ig_id).first()
            if target_ig and not is_ig_lead_for_ig(user_id, target_ig):
                return CustomResponse(
                    general_message="You are not authorized as an IG Lead for this Interest Group."
                ).get_unauthorized_response()

        serializer = IGTaskCreateSerializer(data=mutable_data)
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()

        target_ig = serializer.validated_data["ig"]
        if not is_ig_lead_for_ig(user_id, target_ig):
            return CustomResponse(
                general_message="You are not authorized as an IG Lead for this Interest Group."
            ).get_unauthorized_response()

        validated_skill_ids = serializer.validated_data.pop("skill_ids", [])
        now = DateTimeUtils.get_current_utc_time()

        try:
            with transaction.atomic():
                task = serializer.save(
                    id=str(uuid.uuid4()),
                    active=False,
                    approval_status="pending",
                    usage_count=1,
                    variable_karma=False,
                    bonus_karma=0,
                    bonus_time=None,
                    requested_by=actor_user,
                    requested_at=now,
                    created_by=actor_user,
                    updated_by=actor_user,
                )
                if validated_skill_ids:
                    _sync_task_skills(task.id, validated_skill_ids, user_id)

                task = _base_ig_task_queryset().get(id=task.id)
                log_task_action(
                    action_type=SystemActionLog.ActionType.TASK_CREATE.value,
                    task=task,
                    actor_user=actor_user,
                    subject_user=actor_user,
                    old_data=None,
                    new_data=build_task_snapshot(task, submission_source="ig_lead"),
                    remarks="Task submitted for verification",
                )
        except IntegrityError:
            return CustomResponse(
                message={"hashtag": ["A task with this hashtag already exists."]}
            ).get_failure_response()

        notify_cluster_leads_for_task(task, actor_user, is_resubmission=False)

        return CustomResponse(
            general_message="Task submitted for verification.",
            response={
                "id": str(task.id),
                "hashtag": task.hashtag,
                "title": task.title,
                "approval_status": task.approval_status,
                "active": task.active,
                "ig_id": str(task.ig_id),
                "requested_by": actor_user.full_name,
                "requested_at": task.requested_at.isoformat() if task.requested_at else None,
                "created_by": actor_user.full_name,
                "created_at": task.created_at.isoformat(),
                "updated_by": actor_user.full_name,
                "updated_at": task.updated_at.isoformat(),
            },
        ).get_success_response()


class IGTaskDetailAPI(APIView):
    """
    GET    /api/v1/dashboard/ig/tasks/<task_id>/ — retrieve task detail & feedback
    PUT    /api/v1/dashboard/ig/tasks/<task_id>/ — full update & resubmit
    PATCH  /api/v1/dashboard/ig/tasks/<task_id>/ — partial update & resubmit
    DELETE /api/v1/dashboard/ig/tasks/<task_id>/ — soft-delete unapproved task
    """

    authentication_classes = [CustomizePermission]

    def _get_authorized_task(
        self,
        user_id: str,
        task_id: str,
        action_label: str,
        for_write: bool = False,
        lock: bool = False,
    ):
        if not get_user_ig_lead_codes(user_id):
            return None, CustomResponse(
                general_message=f"You do not have permission to {action_label} this task."
            ).get_unauthorized_response()

        qs = _base_ig_task_queryset()
        if lock:
            qs = qs.select_for_update()
        task = qs.filter(id=task_id, is_deleted=False).first()
        if not task:
            return None, CustomResponse(general_message="Task not found.").get_failure_response(
                status_code=404, http_status_code=status.HTTP_404_NOT_FOUND
            )
        if not task.ig or not is_ig_lead_for_ig(user_id, task.ig):
            return None, CustomResponse(
                general_message=f"You do not have permission to {action_label} this task."
            ).get_unauthorized_response()
        if not _is_ig_lead_editable_task(task):
            return None, CustomResponse(
                general_message=f"You do not have permission to {action_label} this task."
            ).get_unauthorized_response()
        return task, None

    def _update_task(self, request, task_id: str, partial: bool):
        user_id = JWTUtils.fetch_user_id(request)
        if not get_user_ig_lead_codes(user_id):
            return CustomResponse(
                general_message="You do not have permission to edit this task."
            ).get_unauthorized_response()

        actor_user = User.every.filter(id=user_id).first()
        if not actor_user:
            return CustomResponse(general_message="User not found.").get_failure_response(
                status_code=404, http_status_code=status.HTTP_404_NOT_FOUND
            )

        mutable_data, has_skill_ids, skill_ids, payload_error = _normalize_task_payload(request.data)
        if payload_error:
            return payload_error
        if error := _reject_locked_fields(mutable_data):
            return error
        if has_skill_ids:
            mutable_data["skill_ids"] = skill_ids

        target_ig_id = mutable_data.get("ig")
        if target_ig_id:
            target_ig = InterestGroup.objects.filter(id=target_ig_id).first()
            if target_ig and not is_ig_lead_for_ig(user_id, target_ig):
                return CustomResponse(
                    general_message="You do not have permission to edit this task."
                ).get_unauthorized_response()

        now = DateTimeUtils.get_current_utc_time()
        try:
            with transaction.atomic():
                task, error = self._get_authorized_task(
                    user_id, task_id, "edit", for_write=True, lock=True
                )
                if error:
                    return error

                if task.approval_status == "approved":
                    return CustomResponse(
                        general_message="Cannot edit an approved task."
                    ).get_failure_response()

                serializer_cls = IGTaskUpdateSerializer if partial else IGTaskCreateSerializer
                serializer = serializer_cls(task, data=mutable_data, partial=partial)
                if not serializer.is_valid():
                    return CustomResponse(message=serializer.errors).get_failure_response()

                new_ig = serializer.validated_data.get("ig")
                if new_ig and not is_ig_lead_for_ig(user_id, new_ig):
                    return CustomResponse(
                        general_message="You do not have permission to edit this task."
                    ).get_unauthorized_response()

                effective_ig = new_ig or task.ig
                if not effective_ig or effective_ig.status != InterestGroupStatus.ACTIVE.value:
                    return CustomResponse(
                        message={"ig": ["Selected Interest Group is not active."]}
                    ).get_failure_response()

                validated_skill_ids = serializer.validated_data.pop("skill_ids", None)
                old_data = build_task_snapshot(task)
                was_feedback_state = task.approval_status in ("rejected", "changes_requested")

                serializer.save(
                    approval_status="pending",
                    active=False,
                    rejection_reason=None,
                    reviewed_by_admin=None,
                    reviewed_at=None,
                    requested_by=actor_user,
                    requested_at=now,
                    updated_by=actor_user,
                )
                if has_skill_ids and validated_skill_ids is not None:
                    _sync_task_skills(task.id, validated_skill_ids, user_id)

                task = _base_ig_task_queryset().get(id=task.id)
                action_type = (
                    SystemActionLog.ActionType.TASK_RESUBMIT.value
                    if was_feedback_state
                    else SystemActionLog.ActionType.TASK_UPDATE.value
                )
                remarks = (
                    "Task resubmitted for verification"
                    if was_feedback_state
                    else "Task updated and submitted for verification"
                )
                log_task_action(
                    action_type=action_type,
                    task=task,
                    actor_user=actor_user,
                    subject_user=actor_user,
                    old_data=old_data,
                    new_data=build_task_snapshot(task, submission_source="ig_lead"),
                    remarks=remarks,
                )
        except IntegrityError:
            return CustomResponse(
                message={"hashtag": ["A task with this hashtag already exists."]}
            ).get_failure_response()

        notify_cluster_leads_for_task(task, actor_user, is_resubmission=True)

        return CustomResponse(
            general_message="Task updated and resubmitted for verification.",
            response=IGTaskSerializer(task).data,
        ).get_success_response()

    @extend_schema(
        tags=["Dashboard - Ig"],
        description="Retrieve details and review feedback for an IG task.",
        responses={200: IGTaskSerializer},
    )
    def get(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        task, error = self._get_authorized_task(user_id, task_id, "view")
        if error:
            return error
        return CustomResponse(response=IGTaskSerializer(task).data).get_success_response()

    @extend_schema(
        tags=["Dashboard - Ig"],
        description="Replace and resubmit an IG task for verification.",
        request=IGTaskCreateSerializer,
        responses={200: IGTaskSerializer},
    )
    def put(self, request, task_id):
        return self._update_task(request, task_id, partial=False)

    @extend_schema(
        tags=["Dashboard - Ig"],
        description="Partially update and resubmit an IG task for verification.",
        request=IGTaskUpdateSerializer,
        responses={200: IGTaskSerializer},
    )
    def patch(self, request, task_id):
        return self._update_task(request, task_id, partial=True)

    @extend_schema(
        tags=["Dashboard - Ig"],
        description="Soft-delete an unapproved IG task and record deletion in audit history.",
        responses={
            200: inline_serializer(
                "IGTaskDeleteResponse",
                fields={
                    "task_id": s.CharField(),
                    "deleted_by": s.CharField(),
                    "deleted_at": s.CharField(),
                },
            )
        },
    )
    def delete(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        if not get_user_ig_lead_codes(user_id):
            return CustomResponse(
                general_message="You do not have permission to delete this task."
            ).get_unauthorized_response()

        actor_user = User.every.filter(id=user_id).first()
        if not actor_user:
            return CustomResponse(general_message="User not found.").get_failure_response(
                status_code=404, http_status_code=status.HTTP_404_NOT_FOUND
            )

        now = DateTimeUtils.get_current_utc_time()

        with transaction.atomic():
            task, error = self._get_authorized_task(
                user_id, task_id, "delete", for_write=True, lock=True
            )
            if error:
                return error

            if task.approval_status == "approved":
                return CustomResponse(
                    general_message="Cannot delete an approved task."
                ).get_failure_response()

            old_data = build_task_snapshot(task)
            task.is_deleted = True
            task.active = False
            task.deleted_at = now
            task.deleted_by = actor_user
            task.updated_by = actor_user
            task.save(
                update_fields=[
                    "is_deleted",
                    "active",
                    "deleted_at",
                    "deleted_by",
                    "updated_by",
                    "updated_at",
                ]
            )
            log_task_action(
                action_type=SystemActionLog.ActionType.TASK_DELETE.value,
                task=task,
                actor_user=actor_user,
                subject_user=task.requested_by or actor_user,
                old_data=old_data,
                new_data=build_task_snapshot(task),
                remarks="Task soft-deleted by IG Lead",
            )

        return CustomResponse(
            general_message="Task deleted successfully.",
            response={
                "task_id": str(task.id),
                "deleted_by": actor_user.full_name,
                "deleted_at": task.deleted_at.isoformat(),
            },
        ).get_success_response()


class IGTaskHistoryAPI(APIView):
    """GET /api/v1/dashboard/ig/tasks/<task_id>/history/ — chronological audit log."""

    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=["Dashboard - Ig"],
        description="Retrieve paginated chronological audit history for an IG task.",
        parameters=[
            OpenApiParameter("action_type", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("actor_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("date_from", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("date_to", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
        ],
        responses={200: IGTaskAuditLogSerializer(many=True)},
    )
    def get(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        jwt_roles = JWTUtils.fetch_role(request)

        task = TaskList.objects.select_related("ig").filter(id=task_id).first()
        if not task:
            return CustomResponse(general_message="Task not found.").get_failure_response(
                status_code=404, http_status_code=status.HTTP_404_NOT_FOUND
            )

        admin_access = is_admin_user(user_id, jwt_roles)
        cluster_categories = get_user_cluster_lead_categories(user_id)
        ig_category = (task.ig.category or "").strip().lower() if task.ig else None
        ig_lead_origin = is_ig_lead_submitted_task(task)
        cluster_access = bool(ig_lead_origin and ig_category and ig_category in cluster_categories)
        ig_lead_access = bool(ig_lead_origin and task.ig and is_ig_lead_for_ig(user_id, task.ig))

        if not (admin_access or cluster_access or ig_lead_access):
            return CustomResponse(
                general_message="You do not have permission to view history for this task."
            ).get_unauthorized_response()

        queryset = SystemActionLog.objects.select_related("actor_user").filter(
            entity_name="task_list",
            entity_id=str(task.id),
        )

        if action_type := request.query_params.get("action_type"):
            queryset = queryset.filter(action_type=action_type)
        if actor_id := request.query_params.get("actor_id"):
            queryset = queryset.filter(actor_user_id=actor_id)
        if date_from := request.query_params.get("date_from"):
            parsed_from = _parse_filter_dt(date_from, is_end=False)
            if not parsed_from:
                return CustomResponse(
                    general_message="Invalid date_from format. Use ISO-8601."
                ).get_failure_response()
            queryset = queryset.filter(created_at__gte=parsed_from)
        if date_to := request.query_params.get("date_to"):
            parsed_to = _parse_filter_dt(date_to, is_end=True)
            if not parsed_to:
                return CustomResponse(
                    general_message="Invalid date_to format. Use ISO-8601."
                ).get_failure_response()
            queryset = queryset.filter(created_at__lte=parsed_to)

        queryset = queryset.order_by("-created_at", "-pk")

        paginated = CommonUtils.get_paginated_queryset(
            queryset,
            request,
            search_fields=["action_type", "remarks", "actor_user__full_name"],
            sort_fields={"created_at": "created_at"},
        )
        data = IGTaskAuditLogSerializer(paginated.get("queryset"), many=True).data
        return CustomResponse().paginated_response(
            data=data,
            pagination=paginated.get("pagination"),
        )
