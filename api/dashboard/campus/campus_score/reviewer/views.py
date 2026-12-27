"""Review queue, detail and actions for CAT and Admin. A reviewer can't act on
submissions from a campus they belong to; revoke is Admin only."""
import datetime

from django.db.models import Exists, OuterRef, Q, Subquery
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.views import APIView

from db.campus_submission import CampusSubmission, CampusSubmissionIgLink
from db.mentor import SystemActionLog
from db.user import User
from utils.permission import CustomizePermission, JWTUtils, has_role, role_required
from utils.response import CustomResponse
from utils.utils import CommonUtils

from .. import audit, queries
from ..errors import SubmissionError, error_response, failure, not_found
from ..permissions import REVIEWER_ROLES, REVOKE_ROLES
from . import services
from .serializers import ReviewActionSerializer, queue_item, review_detail

TAGS = ["Dashboard - Campus Score Review"]
DEFAULT_QUEUE_STATUSES = [CampusSubmission.Status.SUBMITTED, CampusSubmission.Status.RESUBMITTED]
SORT_FIELDS = {"submitted_at": "submitted_at", "updated_at": "updated_at", "created_at": "created_at"}


def _actor(request):
    return User.objects.get(id=JWTUtils.fetch_user_id(request))


def _parse_date(value):
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _last_submitted_at():
    """When the submission was last submitted or resubmitted."""
    return Subquery(
        SystemActionLog.objects.filter(
            entity_name=audit.SUBMISSION_ENTITY,
            entity_id=OuterRef("pk"),
            action_type=audit.ActionType.CAMPUS_SUB_SUBMIT,
        ).order_by("-created_at").values("created_at")[:1]
    )


class CampusReviewQueueAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(REVIEWER_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Submissions waiting for review, oldest first (default status SUBMITTED, RESUBMITTED). "
            "Drafts are never listed. can_review is false for submissions from your own campus."
        ),
        parameters=[
            OpenApiParameter("status", str, description="Comma-separated statuses; DRAFT isn't allowed"),
            OpenApiParameter("submission_type", str, description="LC, MUMENT, IP or CVP"),
            OpenApiParameter("org_id", str),
            OpenApiParameter("ig_id", str),
            OpenApiParameter("date_from", str, description="Submitted on or after (YYYY-MM-DD)"),
            OpenApiParameter("date_to", str, description="Submitted on or before (YYYY-MM-DD)"),
            OpenApiParameter("search", str, description="Matches title or campus"),
            OpenApiParameter("sortBy", str, description="submitted_at, updated_at or created_at"),
            OpenApiParameter("pageIndex", int),
            OpenApiParameter("perPage", int),
        ],
    )
    def get(self, request):
        params = request.query_params
        statuses = DEFAULT_QUEUE_STATUSES
        if params.get("status"):
            statuses = [s.strip() for s in params["status"].split(",") if s.strip()]
            invalid = [s for s in statuses if s not in queries.REVIEWER_VISIBLE_STATUSES]
            if invalid:
                return failure(f"Invalid status: {', '.join(invalid)}")

        queryset = queries.reviewer_submissions().filter(status__in=statuses)

        if submission_type := params.get("submission_type"):
            if submission_type not in CampusSubmission.SubmissionType.values:
                return failure("Invalid submission_type.")
            queryset = queryset.filter(submission_type=submission_type)
        if org_id := params.get("org_id"):
            queryset = queryset.filter(org_id=org_id)
        if ig_id := params.get("ig_id"):
            has_ig = CampusSubmissionIgLink.objects.filter(
                submission=OuterRef("pk"), ig_id=ig_id, deleted_at__isnull=True,
            )
            queryset = queryset.filter(Q(Exists(has_ig)) | Q(impact_project__ig_id=ig_id))

        queryset = queryset.annotate(submitted_at=_last_submitted_at())
        for key, lookup in (("date_from", "submitted_at__date__gte"), ("date_to", "submitted_at__date__lte")):
            if params.get(key):
                day = _parse_date(params[key])
                if day is None:
                    return failure(f"{key} must be YYYY-MM-DD.")
                queryset = queryset.filter(**{lookup: day})

        queryset = queryset.select_related("org", "created_by").order_by("submitted_at", "pk")
        paginated = CommonUtils.get_paginated_queryset(
            queryset, request, ["title", "org__title", "org__code"], SORT_FIELDS,
        )
        own_campuses = queries.reviewer_campus_ids(JWTUtils.fetch_user_id(request))
        data = [queue_item(sub, own_campuses) for sub in paginated["queryset"]]
        return CustomResponse().paginated_response(data=data, pagination=paginated["pagination"])


class CampusReviewDetailAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(REVIEWER_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Full submission detail with campus, timeline, duplicate warnings and allowed actions. "
            "A DRAFT returns 404."
        ),
    )
    def get(self, request, submission_id):
        submission = (
            queries.reviewer_submissions().filter(id=submission_id)
            .select_related(*queries.DETAIL_FIELD.values(), "org", "reviewed_by", "created_by")
            .first()
        )
        if submission is None:
            return not_found()
        can_review = submission.org_id not in queries.reviewer_campus_ids(JWTUtils.fetch_user_id(request))
        allowed = services.allowed_actions(submission, can_review, has_role(request, REVOKE_ROLES))
        return CustomResponse(response=review_detail(submission, allowed, can_review)).get_success_response()


class _ReviewActionAPI(APIView):
    """POST {"note": "..."} to run `action` on a submission."""

    authentication_classes = [CustomizePermission]
    action = None
    done_message = None

    def _run(self, request, submission_id):
        serializer = ReviewActionSerializer(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()
        try:
            submission = services.review_submission(
                submission_id, _actor(request), self.action, serializer.validated_data.get("note"),
            )
        except SubmissionError as e:
            return error_response(e)
        return CustomResponse(
            general_message=self.done_message,
            response={"id": submission.id, "status": submission.status},
        ).get_success_response()


class CampusReviewApproveAPI(_ReviewActionAPI):
    action = services.APPROVE
    done_message = "Submission approved and points awarded."

    @role_required(REVIEWER_ROLES)
    @extend_schema(
        tags=TAGS, request=ReviewActionSerializer,
        description="SUBMITTED / RESUBMITTED -> APPROVED with an AWARD ledger row. The note is optional.",
    )
    def post(self, request, submission_id):
        return self._run(request, submission_id)


class CampusReviewRequestChangesAPI(_ReviewActionAPI):
    action = services.REQUEST_CHANGES
    done_message = "Changes requested."

    @role_required(REVIEWER_ROLES)
    @extend_schema(
        tags=TAGS, request=ReviewActionSerializer,
        description="SUBMITTED / RESUBMITTED -> CHANGES_REQUESTED. The note is required.",
    )
    def post(self, request, submission_id):
        return self._run(request, submission_id)


class CampusReviewRejectAPI(_ReviewActionAPI):
    action = services.REJECT
    done_message = "Submission rejected."

    @role_required(REVIEWER_ROLES)
    @extend_schema(
        tags=TAGS, request=ReviewActionSerializer,
        description="SUBMITTED / RESUBMITTED -> REJECTED. The note is required.",
    )
    def post(self, request, submission_id):
        return self._run(request, submission_id)


class CampusReviewRevokeAPI(_ReviewActionAPI):
    action = services.REVOKE
    done_message = "Approval revoked and points reversed."

    @role_required(REVOKE_ROLES)
    @extend_schema(
        tags=TAGS, request=ReviewActionSerializer,
        description="Admin only. APPROVED -> REVOKED (final) with a negative REVERSAL ledger row. Note required.",
    )
    def post(self, request, submission_id):
        return self._run(request, submission_id)
