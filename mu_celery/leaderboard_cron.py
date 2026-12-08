import json
import datetime
from celery import shared_task
from django.core.cache import cache
from django.db.models import Count, Exists, OuterRef, Prefetch, Subquery, Sum, Q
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
    from db.intern import InternKarmaActivityLog
    from db.task import KarmaActivityLog

    start, next_month = DateTimeUtils.get_current_month_range()
    month = {"created_at__gte": start, "created_at__lt": next_month}
    ordinary = KarmaActivityLog.objects.filter(appraiser_approved=True, **month)
    intern = InternKarmaActivityLog.objects.filter(**month)

    def college_total(awards):
        # Match each award once, even if its user has multiple membership rows.
        members = UserOrganizationLink.objects.filter(org_id=OuterRef(OuterRef("pk")))
        total = (
            awards.filter(user_id__in=members.values("user_id"))
            .order_by().values(group=Value(1))
            .annotate(total=Sum("karma")).values("total")
        )
        return Coalesce(Subquery(total), Value(0))

    colleges = (
        Organization.objects.filter(org_type=OrganizationType.COLLEGE.value)
        .filter(
            Q(user_organization_link_org__user_id__in=ordinary.values("user_id"))
            | Q(user_organization_link_org__user_id__in=intern.values("user_id"))
        )
        .values("id", "code", "title")
        .annotate(
            students=Count("user_organization_link_org__user_id", distinct=True),
            total_karma=college_total(ordinary) + college_total(intern),
        )
        .order_by("-total_karma", "id")[:20]
    )
    return list(colleges)
