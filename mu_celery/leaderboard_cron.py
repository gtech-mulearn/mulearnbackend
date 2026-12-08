import json
import datetime
from celery import shared_task
from django.core.cache import cache
from django.db.models import Exists, OuterRef, Prefetch, Subquery, Sum, Q
from django.db.models.functions import Coalesce
from django.db.models import Value
from db.user import User, UserRoleLink
from db.organization import Organization, UserOrganizationLink
from utils.types import OrganizationType, RoleType
from utils.utils import DateTimeUtils

STUDENTS_ALL_KEY = "leaderboard:students:all"
TTL = 60 * 60 * 13  # 13 hours


def _get_user_karma(user):
    try:
        return user.wallet_user.karma or 0
    except Exception:
        return 0


def _build_students_leaderboard():
    """Runs the DB query and returns a plain list of dicts."""
    is_student = UserRoleLink.objects.filter(
        user_id=OuterRef("pk"),
        role__title=RoleType.STUDENT.value,
    )
    in_college = UserOrganizationLink.objects.filter(
        user_id=OuterRef("pk"),
        org__org_type=OrganizationType.COLLEGE.value,
    )

    students = (
        User.objects
        .filter(exist_in_guild=True)
        .filter(Exists(is_student), Exists(in_college))
        .select_related("wallet_user")
        .only("id", "muid", "full_name", "wallet_user__karma")
        .prefetch_related(
            Prefetch(
                "user_organization_link_user",
                queryset=UserOrganizationLink.objects
                    .filter(org__org_type=OrganizationType.COLLEGE.value)
                    .select_related("org")
                    .only("user_id", "org__title"),
                to_attr="colleges",
            )
        )
        .order_by("-wallet_user__karma")[:20]
    )

    return [
        {
            "muid": u.muid,
            "full_name": u.full_name,
            "total_karma": _get_user_karma(u),
            "institution": u.colleges[0].org.title if u.colleges else None,
            "profile_pic": str(u.profile_pic) if u.profile_pic else None,
        }
        for u in students
    ]


def _intern_karma_this_month(user_path, start, next_month):
    """
    Subquery: intern karma earned this month, for the outer row. Intern karma
    is logged in intern_karma_activity_log, not karma_activity_log, so the
    monthly boards add it on top. user_path is the lookup from the log row to
    the outer row (for example "user" for users).
    """
    from db.intern import InternKarmaActivityLog

    return Coalesce(
        Subquery(
            InternKarmaActivityLog.objects.filter(
                **{user_path: OuterRef("pk")},
                created_at__gte=start,
                created_at__lt=next_month,
            )
            .order_by()
            .values(user_path)
            .annotate(total=Sum("karma"))
            .values("total")[:1]
        ),
        Value(0),
    )


def _build_students_monthly_leaderboard():
    """Build the monthly student board and return a plain list of dicts.

    profile_pic is resolved here (once per cron run) so the view never
    touches the filesystem at request time.
    """
    start, next_month = DateTimeUtils.get_current_month_range()

    is_student = UserRoleLink.objects.filter(
        user_id=OuterRef("pk"),
        role__title=RoleType.STUDENT.value,
    )
    in_college = UserOrganizationLink.objects.filter(
        user_id=OuterRef("pk"),
        org__org_type=OrganizationType.COLLEGE.value,
    )

    students = (
        User.objects
        .filter(exist_in_guild=True)
        .filter(Exists(is_student), Exists(in_college))
        .only("id", "muid", "full_name")
        .prefetch_related(
            Prefetch(
                "user_organization_link_user",
                queryset=UserOrganizationLink.objects
                    .filter(org__org_type=OrganizationType.COLLEGE.value)
                    .select_related("org")
                    .only("user_id", "org__title"),
                to_attr="colleges",
            )
        )
        .annotate(
            total_karma=Coalesce(
                Sum(
                    "karma_activity_log_user__karma",
                    filter=Q(
                        karma_activity_log_user__created_at__gte=start,
                        karma_activity_log_user__created_at__lt=next_month,
                    ),
                ),
                Value(0),
            )
            + _intern_karma_this_month("user", start, next_month)
        )
        .order_by("-total_karma")[:20]
    )

    return [
        {
            "muid": u.muid,
            "full_name": u.full_name,
            "total_karma": u.total_karma,
            "institution": u.colleges[0].org.title if u.colleges else None,
            "profile_pic": str(u.profile_pic) if u.profile_pic else None,
        }
        for u in students
    ]


@shared_task
def refresh_leaderboards():
    # Board 1 — students all-time
    data = _build_students_leaderboard()
    cache.set(STUDENTS_ALL_KEY, json.dumps(data), timeout=TTL)
    print(f"[leaderboard_cron] students:all pushed — {len(data)} rows")

    # Board 2 — students monthly
    month_label = datetime.datetime.utcnow().strftime("%Y-%m")
    monthly_key = f"leaderboard:students:month:{month_label}"
    monthly_data = _build_students_monthly_leaderboard()
    cache.set(monthly_key, json.dumps(monthly_data), timeout=TTL)
    print(f"[leaderboard_cron] students:month:{month_label} pushed — {len(monthly_data)} rows")

    # Board 3 — college monthly
    college_monthly_key = f"leaderboard:college:month:{month_label}"
    college_monthly_data = _build_college_monthly_leaderboard()
    cache.set(college_monthly_key, json.dumps(college_monthly_data), timeout=TTL)
    print(f"[leaderboard_cron] college:month:{month_label} pushed — {len(college_monthly_data)} rows")


def _build_college_monthly_leaderboard():
    """Build the monthly college board and return a plain list of dicts."""
    from django.db.models import Sum, Q, Count, F
    from django.db.models.functions import Coalesce
    from django.db.models import Value
    from db.organization import Organization
    from utils.types import OrganizationType

    start, next_month = DateTimeUtils.get_current_month_range()

    colleges = (
        Organization.objects.filter(
            org_type=OrganizationType.COLLEGE.value,
            user_organization_link_org__user__karma_activity_log_user__created_at__gte=start,
            user_organization_link_org__user__karma_activity_log_user__created_at__lt=next_month,
            user_organization_link_org__user__karma_activity_log_user__appraiser_approved=True,
        )
        .annotate(
            total_karma=Coalesce(
                Sum(
                    "user_organization_link_org__user__karma_activity_log_user__karma",
                    filter=Q(
                        user_organization_link_org__user__karma_activity_log_user__created_at__gte=start,
                        user_organization_link_org__user__karma_activity_log_user__created_at__lt=next_month,
                    ),
                ),
                Value(0),
            )
            + _intern_karma_this_month("user__user_organization_link_user__org", start, next_month),
            students=Count("user_organization_link_org__user", distinct=True),
        )
        .values("id", "code", "title", "total_karma", "students")
        .order_by("-total_karma")[:20]
    )

    # Colleges whose only karma this month is intern karma have no
    # karma_activity_log row, so the query above can't list them.
    from db.intern import InternKarmaActivityLog
    from db.task import KarmaActivityLog

    org_path = "user__user_organization_link_user__org"
    month = {"created_at__gte": start, "created_at__lt": next_month}
    intern_rows = InternKarmaActivityLog.objects.filter(**{org_path: OuterRef("pk")}, **month)
    approved_rows = KarmaActivityLog.objects.filter(
        **{org_path: OuterRef("pk")}, appraiser_approved=True, **month
    )
    intern_only = (
        Organization.objects.filter(org_type=OrganizationType.COLLEGE.value)
        .filter(Exists(intern_rows))
        .exclude(Exists(approved_rows))
        .annotate(
            total_karma=_intern_karma_this_month(org_path, start, next_month),
            students=Subquery(
                intern_rows.order_by()
                .values(org_path)
                .annotate(n=Count("user", distinct=True))
                .values("n")[:1]
            ),
        )
        .values("id", "code", "title", "total_karma", "students")
        .order_by("-total_karma")[:20]
    )

    merged = list(colleges) + list(intern_only)
    merged.sort(key=lambda row: row["total_karma"], reverse=True)
    return merged[:20]


