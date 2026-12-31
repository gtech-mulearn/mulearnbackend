"""Admin activity log for campus score: the campus submission and CVP task rows
of system_action_log (there is no separate campus log)."""
from django.db.models import Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.views import APIView

from db.campus_submission import CampusSubmission
from db.mentor import SystemActionLog
from utils.permission import CustomizePermission, role_required
from utils.response import CustomResponse
from utils.utils import CommonUtils

from .. import audit
from ..dates import filter_ist_dates
from ..errors import failure
from ..permissions import LOG_ROLES
from .serializers import log_row


class CampusSubmissionLogAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(LOG_ROLES)
    @extend_schema(
        tags=["Dashboard - Campus Score Review"],
        description="Admin only. Campus submission and CVP task history, newest first.",
        parameters=[
            OpenApiParameter("entity_name", str, description="campus_submission or campus_cvp_task"),
            OpenApiParameter("entity_id", str),
            OpenApiParameter("submission_id", str),
            OpenApiParameter("org_id", str, description="Rows for this campus's submissions"),
            OpenApiParameter("action_type", str, description="Comma-separated"),
            OpenApiParameter("actor", str, description="MUID or user id"),
            OpenApiParameter("date_from", str, description="YYYY-MM-DD, IST"),
            OpenApiParameter("date_to", str, description="YYYY-MM-DD, IST"),
            OpenApiParameter("pageIndex", int),
            OpenApiParameter("perPage", int),
        ],
    )
    def get(self, request):
        params = request.query_params
        queryset = SystemActionLog.objects.filter(
            entity_name__in=audit.CAMPUS_ENTITIES, action_type__in=audit.CAMPUS_ACTIONS,
        )

        if entity_name := params.get("entity_name"):
            if entity_name not in audit.CAMPUS_ENTITIES:
                return failure("Invalid entity_name.")
            queryset = queryset.filter(entity_name=entity_name)
        if entity_id := params.get("entity_id"):
            queryset = queryset.filter(entity_id=entity_id)
        if submission_id := params.get("submission_id"):
            queryset = queryset.filter(entity_name=audit.SUBMISSION_ENTITY, entity_id=submission_id)
        if org_id := params.get("org_id"):
            queryset = queryset.filter(
                entity_name=audit.SUBMISSION_ENTITY,
                entity_id__in=CampusSubmission.objects.filter(org_id=org_id).values("id"),
            )
        if action_types := params.get("action_type"):
            wanted = [a.strip() for a in action_types.split(",") if a.strip()]
            invalid = [a for a in wanted if a not in audit.CAMPUS_ACTIONS]
            if invalid:
                return failure(f"Invalid action_type: {', '.join(invalid)}")
            queryset = queryset.filter(action_type__in=wanted)
        if actor := params.get("actor"):
            queryset = queryset.filter(Q(actor_user_id=actor) | Q(actor_user__muid=actor))
        queryset, error = filter_ist_dates(queryset, "created_at", params)
        if error:
            return failure(error)

        queryset = queryset.select_related("actor_user").order_by("-created_at", "-pk")
        paginated = CommonUtils.get_paginated_queryset(queryset, request, [])
        data = [log_row(row) for row in paginated["queryset"]]
        return CustomResponse().paginated_response(data=data, pagination=paginated["pagination"])
