from datetime import datetime
from django.db.models import Sum, F, Value, Count, Q, Prefetch, Subquery, OuterRef, IntegerField
from django.db.models.functions import Concat, Coalesce
from rest_framework.views import APIView
from . import serializers
from db.task import TaskList, InterestGroup
from db.organization import Organization, UserOrganizationLink
from db.user import User, UserRoleLink, UserMentor, MentorScopeGrant, MentorApplication
from db.mentor import MentorshipSession, MentorshipSessionUserLink
from utils.response import CustomResponse
from utils.types import OrganizationType, RoleType
from .boards import (
    college_board, monthly_college_board, monthly_student_board, paginated_board, paginated_rows, ranked_rows,
    student_board,
)
from drf_spectacular.utils import OpenApiParameter, extend_schema
import json
import logging
import time
from django.core.cache import cache
from building_blocks import request_deadline
from building_blocks.cache import claim, let_go, state
from mu_celery.leaderboard_cron import _build_students_leaderboard, STUDENTS_ALL_KEY, TTL

logger = logging.getLogger(__name__)

# Fixed cache keys for the two parameterless Wadhwani boards.
WADHWANI_COLLEGE_KEY = "leaderboard:wadhwani:college"
WADHWANI_ZONAL_KEY = "leaderboard:wadhwani:zonal"
WADHWANI_TTL = 60 * 15

# Searched and paged monthly requests read a ranked snapshot of the whole
# monthly board, so the monthly sums run at most once per TTL per board.
RANKED_TTL = 60 * 15


def safe_cache_get(key):
    try:
        return cache.get(key)
    except Exception as e:
        logger.warning(f"Cache get failed for key '{key}': {e}")
        return None


def safe_cache_set(key, value, timeout=None):
    try:
        cache.set(key, value, timeout=timeout)
    except Exception as e:
        logger.warning(f"Cache set failed for key '{key}': {e}")


def get_or_rebuild_leaderboard(cache_key, builder_fn, timeout=TTL):
    """Retrieves leaderboard from cache, or rebuilds with an atomic lock guard

    to prevent cache stampedes when concurrent requests miss the cache.
    """
    # 1. Fast path: check cache
    cached = safe_cache_get(cache_key)
    if cached:
        return json.loads(cached)

    # 2. Try acquiring atomic rebuild lock. The lock is state; the board it guards stays on the
    # evictable cache. It lasts as long as the build's claim (issue 0033), so it lapses only under a
    # build that runs longer than that, and the next request then builds beside it. Only its holder
    # lets go of it.
    lock_key = f"lock:{cache_key}"
    lock = None
    try:
        lock = claim(state, lock_key, request_deadline.FILL_CLAIM_SECONDS)
        acquired_lock = lock is not None
    except Exception:
        # If Redis is unavailable or lock fails, fail open and execute builder directly
        acquired_lock = True

    if acquired_lock:
        try:
            # Re-check cache in case another worker just finished writing it
            cached = safe_cache_get(cache_key)
            if cached:
                return json.loads(cached)

            # Only a single worker executes the DB query, and finishes it even past the request's
            # deadline: stopped, the board would never be cached (issue 0033). When the lock
            # failed open above, filling() still claims in the cache the board is stored in, so
            # one request at a time gets the longer limit.
            with request_deadline.filling(cache_key):
                data = builder_fn()
                safe_cache_set(cache_key, json.dumps(data), timeout=timeout)
            return data
        finally:
            if lock is not None:
                try:
                    let_go(state, lock_key, lock)
                except Exception:
                    pass
    else:
        # Another worker is already rebuilding this board.
        # Wait briefly (up to 3 seconds) for it to complete and read from cache.
        # Polled every 0.1s rather than 0.5s so a waiting request returns as soon
        # as the board is written instead of holding its thread for the rest of
        # a half-second sleep.
        for _ in range(30):
            time.sleep(0.1)
            cached = safe_cache_get(cache_key)
            if cached:
                return json.loads(cached)

        # Fallback if building took longer or timed out
        return builder_fn()


def leaderboard_schema(fields):
    properties = {
        field: {"type": "integer" if field in ("total_karma", "students", "total_students") else "string"}
        for field in fields
    }
    for field in ("institution", "profile_pic"):
        if field in properties:
            properties[field]["nullable"] = True
    row = {"type": "object", "properties": properties}
    ranked_row = {"type": "object", "properties": {**properties, "rank": {"type": "integer", "minimum": 1}}}
    pagination = {
        "type": "object",
        "properties": {
            "count": {"type": "integer"}, "totalPages": {"type": "integer"},
            "isNext": {"type": "boolean"}, "isPrev": {"type": "boolean"},
            "nextPage": {"type": "integer", "nullable": True},
        },
    }
    return extend_schema(
        tags=["Leaderboard"],
        description=(
            "Returns the top 20 by default. Supply any pagination or search parameter for "
            "paged results. Rank is the 1-based position on the full board before search."
        ),
        parameters=[
            OpenApiParameter("pageIndex", int, description="Page number, starting at 1."),
            OpenApiParameter("perPage", int, description="Rows per page (default 10)."),
            OpenApiParameter("search", str, description="Partial name or MUID for students, title or code for colleges."),
        ],
        responses={200: {"type": "object", "properties": {"response": {"oneOf": [
            {"type": "array", "items": row},
            {"type": "object", "properties": {"data": {"type": "array", "items": ranked_row}, "pagination": pagination}},
        ]}}}},
    )


def page_requested(request):
    return any(key in request.query_params for key in ("pageIndex", "perPage", "search"))


STUDENT_FIELDS = ("muid", "full_name", "total_karma", "institution", "profile_pic")


class StudentsLeaderboard(APIView):
    @leaderboard_schema(STUDENT_FIELDS)
    def get(self, request):
        if page_requested(request):
            return CustomResponse(response=paginated_board(student_board(), request)).get_success_response()

        data = get_or_rebuild_leaderboard(STUDENTS_ALL_KEY, _build_students_leaderboard)
        return CustomResponse(response=data).get_success_response()


class StudentsMonthlyLeaderboard(APIView):
    @leaderboard_schema(STUDENT_FIELDS)
    def get(self, request):
        month_label = datetime.utcnow().strftime("%Y-%m")
        monthly_key = f"leaderboard:students:month:{month_label}"
        if page_requested(request):
            rows = get_or_rebuild_leaderboard(
                f"{monthly_key}:ranked", lambda: ranked_rows(monthly_student_board()), timeout=RANKED_TTL,
            )
            return CustomResponse(response=paginated_rows(rows, request, students=True)).get_success_response()

        from mu_celery.leaderboard_cron import _build_students_monthly_leaderboard

        data = get_or_rebuild_leaderboard(monthly_key, _build_students_monthly_leaderboard)
        return CustomResponse(response=data).get_success_response()


class CollegeLeaderboard(APIView):
    @leaderboard_schema(("id", "code", "title", "total_karma", "total_students"))
    def get(self, request):
        if page_requested(request):
            return CustomResponse(response=paginated_board(college_board(), request)).get_success_response()

        return CustomResponse(response=list(college_board()[:20])).get_success_response()


class CollegeMonthlyLeaderboard(APIView):
    @leaderboard_schema(("id", "code", "title", "total_karma", "students"))
    def get(self, request):
        month_label = datetime.utcnow().strftime("%Y-%m")
        college_monthly_key = f"leaderboard:college:month:{month_label}"
        if page_requested(request):
            rows = get_or_rebuild_leaderboard(
                f"{college_monthly_key}:ranked", lambda: ranked_rows(monthly_college_board()), timeout=RANKED_TTL,
            )
            return CustomResponse(response=paginated_rows(rows, request, students=False)).get_success_response()

        from mu_celery.leaderboard_cron import _build_college_monthly_leaderboard

        data = get_or_rebuild_leaderboard(college_monthly_key, _build_college_monthly_leaderboard)
        return CustomResponse(response=data).get_success_response()

class WadhwaniCollegeLeaderboard(APIView):
    @extend_schema(
        tags=['Leaderboard'],
        description="Retrieve Wadhwani College Leaderboard.",
        responses={200: serializers.WadhwaniCollegeLeaderboardSerializer},
    )
    def get(self, request):
        wadhwani_hashtags = [
            "#lp24-interpersonalskills",
            "#lp24-professional",
            "#lp24-obtainanappropriatejob",
            "#ge-speaking-listening",
            "#ge-problemsolving",
            "#cl-entrp-customer",
            "#cl-entrp-mindset",
            "#cl-entrp-intro",
        ]

        # No parameters, so one fixed key. This is a five-table join with SUM and
        # COUNT(DISTINCT) on a public endpoint; it is rebuilt at most once per
        # TTL (behind the same stampede guard as the student boards) and may
        # therefore lag karma changes by up to 15 minutes.
        leaderboard_data = get_or_rebuild_leaderboard(
            WADHWANI_COLLEGE_KEY,
            lambda: self._build(wadhwani_hashtags),
            timeout=WADHWANI_TTL,
        )
        return CustomResponse(response=leaderboard_data).get_success_response()

    @staticmethod
    def _build(wadhwani_hashtags):
        wadhwani_task_ids = list(TaskList.objects.filter(
            hashtag__in=wadhwani_hashtags
        ).values_list("id", flat=True))


        college_leaderboard = (
            Organization.objects.filter(
                org_type=OrganizationType.COLLEGE.value,
                user_organization_link_org__user__user_role_link_user__role__title=RoleType.STUDENT.value,
                user_organization_link_org__user__exist_in_guild=True,
                user_organization_link_org__user__karma_activity_log_user__task__in=wadhwani_task_ids,
                user_organization_link_org__user__karma_activity_log_user__appraiser_approved=True,
            )
            .annotate(
                total_karma=Coalesce(
                    Sum(
                        "user_organization_link_org__user__karma_activity_log_user__karma",
                        filter=Q(
                            user_organization_link_org__user__karma_activity_log_user__task__in=wadhwani_task_ids
                        ),
                    ),
                    Value(0),
                ),
                students=Count("user_organization_link_org__user", distinct=True),
                institution=F("title"),
            )
            .values("code", "title", "total_karma", "students")
            .order_by("-total_karma")[:12]
        )

        # Plain lists/dicts so the result can be stored as JSON.
        return json.loads(json.dumps(
            serializers.WadhwaniCollegeLeaderboardSerializer(college_leaderboard, many=True).data
        ))



class WadhwaniZonalLeaderboard(APIView):
    @extend_schema(
        tags=['Leaderboard'],
        description="Retrieve Wadhwani Zonal Leaderboard.",
        responses={200: serializers.WadhwaniZoneLeaderboardSerializer},
    )
    def get(self, request):
        wadhwani_hashtags = [
            "#lp24-interpersonalskills",
            "#lp24-professional",
            "#lp24-obtainanappropriatejob",
            "#ge-speaking-listening",
            "#ge-problemsolving",
            "#cl-entrp-customer",
            "#cl-entrp-mindset",
            "#cl-entrp-intro",
        ]

        # Cached exactly like WadhwaniCollegeLeaderboard above.
        response_data = get_or_rebuild_leaderboard(
            WADHWANI_ZONAL_KEY,
            lambda: self._build(wadhwani_hashtags),
            timeout=WADHWANI_TTL,
        )
        return CustomResponse(response=response_data).get_success_response()

    @staticmethod
    def _build(wadhwani_hashtags):
        wadhwani_task_ids = list(
            TaskList.objects.filter(hashtag__in=wadhwani_hashtags).values_list("id", flat=True)
        )

        zone_leaderboard = (
            Organization.objects.filter(
                org_type=OrganizationType.COLLEGE.value,
                user_organization_link_org__user__user_role_link_user__role__title=RoleType.STUDENT.value,
                user_organization_link_org__user__exist_in_guild=True,
                user_organization_link_org__user__karma_activity_log_user__task__in=wadhwani_task_ids,
                user_organization_link_org__user__karma_activity_log_user__appraiser_approved=True,
            )
            .annotate(
                zone_name=F("district__zone__name"),
                total_karma=Coalesce(
                    Sum(
                        "user_organization_link_org__user__karma_activity_log_user__karma",
                        filter=Q(
                            user_organization_link_org__user__karma_activity_log_user__task__in=wadhwani_task_ids
                        ),
                    ),
                    Value(0),
                ),
                students=Count("user_organization_link_org__user", distinct=True),
            )
            .values("zone_name")
            .annotate(
                total_karma=F("total_karma"),
                students=F("students"),
            )
            .order_by("-total_karma")[:20]
        )

        return json.loads(json.dumps(
            serializers.WadhwaniZoneLeaderboardSerializer(zone_leaderboard, many=True).data
        ))


class IGMentorLeaderboard(APIView):
    @extend_schema(
        tags=['Leaderboard'],
        description=(
            "Retrieve the mentor leaderboard for a specific Interest Group. "
            "Mentors are ranked primarily by the number of COMPLETED sessions in that IG, "
            "with total karma as a tiebreaker."
        ),
        responses={200: serializers.IGMentorLeaderboardSerializer(many=True)},
    )
    def get(self, request, ig_id):
        ig = InterestGroup.objects.filter(id=ig_id).first()
        if not ig:
            return CustomResponse(general_message="Interest Group not found").get_failure_response()

        # Sessions completed in this IG by the mentor (linked via MentorshipSessionUserLink)
        completed_sessions_subquery = (
            MentorshipSessionUserLink.objects.filter(
                user_id=OuterRef('user_id'),
                participant_role=MentorshipSessionUserLink.ParticipantRole.MENTOR,
                session__session_type=MentorshipSession.SessionType.IG_SESSION,
                session__entity_id=ig_id,
                session__status=MentorshipSession.Status.COMPLETED,
            )
            .values('user_id')
            .annotate(cnt=Count('id'))
            .values('cnt')
        )

        ig_mentor_user_ids = MentorScopeGrant.objects.filter(
            scope_type=MentorScopeGrant.ScopeType.IG_MENTOR,
            scope_id=str(ig.id),
            is_active=True,
            application__status=MentorApplication.Status.APPROVED,
        ).values_list('application__user_id', flat=True)

        mentor_qs = (
            UserMentor.objects.filter(
                user_id__in=ig_mentor_user_ids,
                is_active=True,
                user__user_ig_link_user__ig=ig,
                user__user_ig_link_user__assignment_type='MENTOR',
                user__user_ig_link_user__is_active=True,
            )
            .select_related('user')
            .only('user_id', 'user__id', 'user__full_name')
            .annotate(
                total_karma=Coalesce(F('user__wallet_user__karma'), Value(0)),
                completed_sessions=Coalesce(
                    Subquery(completed_sessions_subquery, output_field=IntegerField()),
                    Value(0),
                ),
            )
            .distinct()
            .order_by('-completed_sessions', '-total_karma')
        )

        rankings = {mentor.user_id: idx + 1 for idx, mentor in enumerate(mentor_qs)}
        serialized = serializers.IGMentorLeaderboardSerializer(
            mentor_qs,
            many=True,
            context={'ig': ig, 'rankings': rankings},
        )
        return CustomResponse(response=serialized.data).get_success_response()


class CampusMentorLeaderboard(APIView):
    @extend_schema(
        tags=['Leaderboard'],
        description=(
            "Retrieve the mentor leaderboard for a specific campus. "
            "Mentors are ranked primarily by the number of COMPLETED campus sessions, "
            "with total karma as a tiebreaker."
        ),
        responses={200: serializers.CampusMentorLeaderboardSerializer(many=True)},
    )
    def get(self, request, campus_id):
        campus = Organization.objects.filter(
            id=campus_id, org_type=OrganizationType.COLLEGE.value
        ).first()
        if not campus:
            return CustomResponse(general_message="Campus not found").get_failure_response()

        completed_sessions_subquery = (
            MentorshipSessionUserLink.objects.filter(
                user_id=OuterRef('user_id'),
                participant_role=MentorshipSessionUserLink.ParticipantRole.MENTOR,
                session__session_type=MentorshipSession.SessionType.CAMPUS_SESSION,
                session__entity_id=campus_id,
                session__status=MentorshipSession.Status.COMPLETED,
            )
            .values('user_id')
            .annotate(cnt=Count('id'))
            .values('cnt')
        )

        campus_mentor_user_ids = MentorScopeGrant.objects.filter(
            scope_type=MentorScopeGrant.ScopeType.CAMPUS_MENTOR,
            scope_id=str(campus.id),
            is_active=True,
            application__status=MentorApplication.Status.APPROVED,
        ).values_list('application__user_id', flat=True)

        mentor_qs = (
            UserMentor.objects.filter(
                user_id__in=campus_mentor_user_ids,
                is_active=True,
            )
            .select_related('user')
            .only('user_id', 'user__id', 'user__full_name')
            .annotate(
                total_karma=Coalesce(F('user__wallet_user__karma'), Value(0)),
                completed_sessions=Coalesce(
                    Subquery(completed_sessions_subquery, output_field=IntegerField()),
                    Value(0),
                ),
            )
            .order_by('-completed_sessions', '-total_karma')
        )

        rankings = {mentor.user_id: idx + 1 for idx, mentor in enumerate(mentor_qs)}
        serialized = serializers.CampusMentorLeaderboardSerializer(
            mentor_qs,
            many=True,
            context={'rankings': rankings, 'campus': campus},
        )
        return CustomResponse(response=serialized.data).get_success_response()


class CompanyMentorLeaderboard(APIView):
    @extend_schema(
        tags=['Leaderboard'],
        description=(
            "Retrieve the mentor leaderboard for a specific company. "
            "Mentors are ranked primarily by the number of COMPLETED company sessions, "
            "with total karma as a tiebreaker."
        ),
        responses={200: serializers.CompanyMentorLeaderboardSerializer(many=True)},
    )
    def get(self, request, company_id):
        from db.company import Company

        company = Company.objects.filter(id=company_id, status="verified").first()
        if not company or not company.org_id:
            return CustomResponse(general_message="Company not found").get_failure_response()

        completed_sessions_subquery = (
            MentorshipSessionUserLink.objects.filter(
                user_id=OuterRef('user_id'),
                participant_role=MentorshipSessionUserLink.ParticipantRole.MENTOR,
                session__session_type=MentorshipSession.SessionType.COMPANY_SESSION,
                session__entity_id=str(company.org_id),
                session__status=MentorshipSession.Status.COMPLETED,
            )
            .values('user_id')
            .annotate(cnt=Count('id'))
            .values('cnt')
        )

        company_mentor_user_ids = MentorScopeGrant.objects.filter(
            scope_type=MentorScopeGrant.ScopeType.COMPANY_MENTOR,
            scope_id=str(company.org_id),
            is_active=True,
            application__status=MentorApplication.Status.APPROVED,
        ).values_list('application__user_id', flat=True)

        mentor_qs = (
            UserMentor.objects.filter(
                user_id__in=company_mentor_user_ids,
                is_active=True,
            )
            .select_related('user')
            .only('user_id', 'user__id', 'user__full_name')
            .annotate(
                total_karma=Coalesce(F('user__wallet_user__karma'), Value(0)),
                completed_sessions=Coalesce(
                    Subquery(completed_sessions_subquery, output_field=IntegerField()),
                    Value(0),
                ),
            )
            .order_by('-completed_sessions', '-total_karma')
        )

        rankings = {mentor.user_id: idx + 1 for idx, mentor in enumerate(mentor_qs)}
        serialized = serializers.CompanyMentorLeaderboardSerializer(
            mentor_qs,
            many=True,
            context={'rankings': rankings, 'company': company},
        )
        return CustomResponse(response=serialized.data).get_success_response()