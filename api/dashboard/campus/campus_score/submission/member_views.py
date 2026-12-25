from django.db.models import Q
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.views import APIView

from api.dashboard.campus.dash_campus_helper import get_campus_context
from db.user import User
from utils.permission import CustomizePermission, role_required
from utils.response import CustomResponse

from .. import queries
from ..permissions import CAMPUS_LEAD_ROLES

MIN_QUERY_LENGTH = 2
MAX_RESULTS = 20


class CampusMemberSearchAPI(APIView):
    """People search for the submission form. campus_only=true limits it to
    the campus's verified, non-alumni members (Mument people must be)."""

    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=["Dashboard - Campus Score"],
        description="Search active users by name or MUID (partial, case-insensitive). Up to 20 results.",
        parameters=[
            OpenApiParameter("q", str, required=True, description="At least 2 characters"),
            OpenApiParameter("campus_only", bool, description="Only members of your campus"),
        ],
    )
    def get(self, request):
        org, error = get_campus_context(request)
        if error:
            return error

        query = request.query_params.get("q", "").strip()
        if len(query) < MIN_QUERY_LENGTH:
            return CustomResponse(
                general_message=f"Query parameter 'q' needs at least {MIN_QUERY_LENGTH} characters."
            ).get_failure_response()
        campus_only = request.query_params.get("campus_only", "").lower() in ("true", "1")

        # User.objects hides suspended users.
        users = User.objects.filter(Q(full_name__icontains=query) | Q(muid__icontains=query))
        if campus_only:
            users = users.filter(id__in=queries.campus_member_ids(org.id))
        users = list(users.order_by("full_name")[:MAX_RESULTS])
        members = set(queries.campus_member_ids(org.id, [u.id for u in users]))

        data = [
            {
                "id": u.id,
                "full_name": u.full_name,
                "muid": u.muid,
                "profile_pic": u.profile_pic,
                "is_campus_member": u.id in members,
            }
            for u in users
        ]
        return CustomResponse(response={"data": data}).get_success_response()
