from django.db.models import IntegerField, OuterRef, Subquery, Sum
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status as http_status
from rest_framework.views import APIView

from api.dashboard.campus.dash_campus_helper import get_campus_context
from db.campus_submission import CampusPointsLedger, CampusSubmission
from db.user import User
from utils.permission import CustomizePermission, JWTUtils, has_role, role_required
from utils.response import CustomResponse
from utils.utils import CommonUtils

from .. import audit, queries
from ..permissions import CAMPUS_LEAD_ROLES, REVIEWER_ROLES
from . import services
from .serializers import (
    SubmissionCreateSerializer,
    SubmissionListItemSerializer,
    SubmissionUpdateSerializer,
    submission_detail,
    timeline_entry,
)

SORT_FIELDS = {"updated_at": "updated_at", "created_at": "created_at"}
TAGS = ["Dashboard - Campus Score"]


def _failure(message, code=400, errors=None):
    return CustomResponse(general_message=message, message=errors or {}).get_failure_response(
        status_code=code, http_status_code=code,
    )


def _not_found():
    return _failure("Submission not found.", http_status.HTTP_404_NOT_FOUND)


def _from_error(error):
    return _failure(error.message, error.status_code, error.errors)


def _actor(request):
    return User.objects.get(id=JWTUtils.fetch_user_id(request))


def _net_points():
    """Sum of the submission's ledger rows; NULL when it has none."""
    return Subquery(
        CampusPointsLedger.objects.filter(submission=OuterRef("pk"))
        .values("submission")
        .annotate(total=Sum("points"))
        .values("total")[:1],
        output_field=IntegerField(),
    )


class CampusSubmissionListCreateAPI(APIView):
    """GET lists and POST creates the lead's own campus submissions. One class
    for both methods: Django uses the first matching URL pattern only."""

    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=["Dashboard - Campus Score"],
        description="Paginated list of the lead's own campus submissions, excluding deleted ones.",
        parameters=[
            OpenApiParameter("submission_type", str, description="LC, MUMENT, IP or CVP"),
            OpenApiParameter("status", str, description="Comma-separated, e.g. DRAFT,CHANGES_REQUESTED"),
            OpenApiParameter("search", str, description="Matches title"),
            OpenApiParameter("sortBy", str, description="updated_at or created_at, '-' for descending"),
            OpenApiParameter("pageIndex", int),
            OpenApiParameter("perPage", int),
        ],
        responses={200: SubmissionListItemSerializer(many=True)},
    )
    def get(self, request):
        org, error = get_campus_context(request)
        if error:
            return error

        queryset = CampusSubmission.objects.filter(org=org, deleted_at__isnull=True)

        submission_type = request.query_params.get("submission_type")
        if submission_type:
            if submission_type not in CampusSubmission.SubmissionType.values:
                return CustomResponse(general_message="Invalid submission_type.").get_failure_response()
            queryset = queryset.filter(submission_type=submission_type)

        status = request.query_params.get("status")
        if status:
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            invalid = [s for s in statuses if s not in CampusSubmission.Status.values]
            if invalid:
                return CustomResponse(
                    general_message=f"Invalid status: {', '.join(invalid)}"
                ).get_failure_response()
            queryset = queryset.filter(status__in=statuses)

        queryset = queryset.annotate(points=_net_points()).order_by("-updated_at", "-pk")
        paginated = CommonUtils.get_paginated_queryset(queryset, request, ["title"], SORT_FIELDS)
        data = SubmissionListItemSerializer(paginated["queryset"], many=True).data
        return CustomResponse().paginated_response(data=data, pagination=paginated["pagination"])

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=["Dashboard - Campus Score"],
        description=(
            "Create a DRAFT submission with its details and people. Field formats and the "
            "campus's ownership of a linked meeting or event are checked here; required "
            "fields are checked on submit. Send only the details keys "
            "for your submission_type. LC takes no members (participants are in the Drive folder)."
        ),
        request=SubmissionCreateSerializer,
    )
    def post(self, request):
        org, error = get_campus_context(request)
        if error:
            return error

        serializer = SubmissionCreateSerializer(data=request.data, context={"org_id": org.id})
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()

        try:
            submission = services.create_submission(org, _actor(request), serializer.validated_data)
        except services.SubmissionError as e:
            return _from_error(e)
        return CustomResponse(
            general_message="Submission saved as draft.",
            response={
                "id": submission.id,
                "status": submission.status,
                "submission_type": submission.submission_type,
                "title": submission.title,
            },
        ).get_success_response()


class CampusSubmissionDetailAPI(APIView):
    """GET, PATCH and DELETE one of the lead's own campus submissions."""

    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Submission detail: details for its type, members, linked record, latest review, "
            "points and the actions allowed in its current status."
        ),
    )
    def get(self, request, submission_id):
        org, error = get_campus_context(request)
        if error:
            return error
        submission = queries.get_own_submission(org, submission_id)
        if submission is None:
            return _not_found()
        return CustomResponse(response=submission_detail(submission)).get_success_response()

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Edit in DRAFT, CHANGES_REQUESTED or REJECTED (409 otherwise). Every key is optional; "
            "details merge into the stored values; sending members replaces the whole list. "
            "submission_type can't change."
        ),
        request=SubmissionUpdateSerializer,
    )
    def patch(self, request, submission_id):
        org, error = get_campus_context(request)
        if error:
            return error
        submission = queries.get_own_submission(org, submission_id)
        if submission is None:
            return _not_found()
        if submission.status not in queries.EDITABLE_STATUSES:
            return _failure(f"A {submission.status} submission can't be edited.", http_status.HTTP_409_CONFLICT)

        serializer = SubmissionUpdateSerializer(data=request.data, context={"submission": submission})
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()
        try:
            services.update_submission(submission, _actor(request), serializer.validated_data)
        except services.SubmissionError as e:
            return _from_error(e)

        submission = queries.get_own_submission(org, submission_id)
        return CustomResponse(
            general_message="Submission updated.", response=submission_detail(submission),
        ).get_success_response()

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Soft-delete a DRAFT (409 otherwise). An LC draft releases its meeting or event; "
            "an IP draft deletes the impact project it created."
        ),
    )
    def delete(self, request, submission_id):
        org, error = get_campus_context(request)
        if error:
            return error
        submission = queries.get_own_submission(org, submission_id)
        if submission is None:
            return _not_found()
        try:
            services.delete_submission(submission, _actor(request))
        except services.SubmissionError as e:
            return _from_error(e)
        return CustomResponse(general_message="Submission deleted.").get_success_response()


class CampusSubmissionSubmitAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Run the required-field and ownership checks, then DRAFT -> SUBMITTED or "
            "CHANGES_REQUESTED / REJECTED -> RESUBMITTED. A failed check returns 400 listing "
            "every problem; a wrong status returns 409."
        ),
    )
    def post(self, request, submission_id):
        org, error = get_campus_context(request)
        if error:
            return error
        submission = queries.get_own_submission(org, submission_id)
        if submission is None:
            return _not_found()
        try:
            submission = services.submit_submission(submission, _actor(request))
        except services.SubmissionError as e:
            return _from_error(e)
        return CustomResponse(
            general_message="Submission sent for review.",
            response={"id": submission.id, "status": submission.status},
        ).get_success_response()


class CampusSubmissionTimelineAPI(APIView):
    """Status history. A Campus Lead sees their own campus, drafts included;
    CAT and Admin see any campus's submissions except drafts."""

    authentication_classes = [CustomizePermission]

    @role_required([*CAMPUS_LEAD_ROLES, *REVIEWER_ROLES])
    @extend_schema(
        tags=TAGS,
        description="Status history of a submission, oldest first. CAT and Admin get 404 for a DRAFT.",
    )
    def get(self, request, submission_id):
        submission = None
        if has_role(request, REVIEWER_ROLES):
            submission = queries.reviewer_submissions().filter(id=submission_id).first()
        # A lead (also a reviewer who is a lead) still sees their own campus's drafts.
        if submission is None and has_role(request, CAMPUS_LEAD_ROLES):
            org, error = get_campus_context(request)
            if error:
                return error
            submission = queries.get_own_submission(org, submission_id)
        if submission is None:
            return _not_found()

        history = audit.submission_history(submission.id)
        return CustomResponse(
            response={"data": [timeline_entry(row) for row in history]},
        ).get_success_response()
