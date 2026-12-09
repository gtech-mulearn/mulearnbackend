"""Board membership, scoring, and ordering shared by the API and cache builders."""
from django.db.models import (
    Case, Count, Exists, F, Max, OuterRef, Q, Subquery, Sum, Value, When, Window,
)
from django.db.models.functions import Coalesce, RowNumber

from db.intern import InternKarmaActivityLog
from db.organization import Organization, UserOrganizationLink
from db.task import KarmaActivityLog
from db.user import User, UserRoleLink
from utils.types import OrganizationType, RoleType
from utils.utils import CommonUtils, DateTimeUtils


def eligible_students():
    student = UserRoleLink.objects.filter(user_id=OuterRef("pk"), role__title=RoleType.STUDENT.value)
    college = UserOrganizationLink.objects.filter(
        user_id=OuterRef("pk"), org__org_type=OrganizationType.COLLEGE.value,
    )
    return User.objects.filter(Exists(student), Exists(college), exist_in_guild=True)


def student_board():
    return (
        eligible_students().values("id", "muid", "full_name")
        .annotate(total_karma=Coalesce("wallet_user__karma", Value(0)))
        .order_by("-wallet_user__karma", "-wallet_user__updated_at", "wallet_user__created_at", "id")
    )


def monthly_student_board():
    start, end = DateTimeUtils.get_current_month_range()
    month = {"created_at__gte": start, "created_at__lt": end}

    def total_for_user(model):
        awards = (
            model.objects.filter(user_id=OuterRef("pk"), **month).order_by()
            .values("user_id").annotate(total=Sum("karma")).values("total")
        )
        return Coalesce(Subquery(awards), Value(0))

    # Only students who earned karma this month are on the board, as the monthly
    # college board lists only colleges with activity this month. The pk__in
    # check limits the per-student sums to students with an award this month.
    earned = (
        Q(pk__in=KarmaActivityLog.objects.filter(**month).values("user_id"))
        | Q(pk__in=InternKarmaActivityLog.objects.filter(**month).values("user_id"))
    )
    return (
        eligible_students().filter(earned).values("id", "muid", "full_name")
        .annotate(total_karma=total_for_user(KarmaActivityLog) + total_for_user(InternKarmaActivityLog))
        .filter(total_karma__gt=0)
        .order_by("-total_karma", "id")
    )


def college_board():
    return (
        Organization.objects.filter(org_type=OrganizationType.COLLEGE.value)
        .values("id", "code", "title", total_karma=F("cached_total_karma"), total_students=F("cached_member_count"))
        .order_by("-total_karma", "id")
    )


def monthly_college_board():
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
        .order_by("-total_karma", "id")
    )
    return colleges


def display_rows(rows, students):
    rows = list(rows)
    if students and rows:
        institutions = {}
        links = (
            UserOrganizationLink.objects.filter(
                user_id__in=[row["id"] for row in rows], org__org_type=OrganizationType.COLLEGE.value,
            ).order_by("user_id", "pk").values_list("user_id", "org__title")
        )
        for user_id, title in links:
            institutions.setdefault(user_id, title)
        for row in rows:
            user_id = row.pop("id")
            row["institution"] = institutions.get(user_id)
            row["profile_pic"] = User(id=user_id).profile_pic
    return rows


def paginated_board(board, request):
    ranked = board.annotate(rank=Window(RowNumber(), order_by=board.query.order_by))
    search = request.query_params.get("search")
    if search:
        fields = ("full_name", "muid") if board.model is User else ("title", "code")
        matches = Q(**{fields[0] + "__icontains": search}) | Q(**{fields[1] + "__icontains": search})
        # A normal WHERE would remove nonmatches before ROW_NUMBER runs. This
        # per-row window predicate makes Django filter in the outer SELECT.
        ranked = ranked.alias(
            matches_search=Window(Max(Case(When(matches, then=1), default=0)), partition_by=F("id"))
        ).filter(matches_search=1)
    page = CommonUtils.get_paginated_queryset(ranked, request, search_fields=[])
    return {"data": display_rows(page["queryset"], board.model is User), "pagination": page["pagination"]}


def ranked_rows(board):
    """The whole board as plain rows with a 1-based rank, ready to cache."""
    return [{**row, "rank": position} for position, row in enumerate(board, start=1)]


def paginated_rows(rows, request, students):
    """Search and page a cached ranked_rows() list; ranks stay full-board ranks."""
    fields = ["full_name", "muid"] if students else ["title", "code"]
    page = CommonUtils.get_paginated_queryset(rows, request, search_fields=fields)
    return {"data": display_rows(page["queryset"], students), "pagination": page["pagination"]}


def student_profile_rank(user):
    """Count eligible students ahead using the same wallet ordering as student_board."""
    students = eligible_students()
    if not students.filter(pk=user.pk).exists():
        return None
    wallet = getattr(user, "wallet_user", None)
    if wallet is None:
        ahead = Q(wallet_user__isnull=False) | Q(wallet_user__isnull=True, pk__lt=user.pk)
    else:
        tied = Q(wallet_user__karma=wallet.karma)
        same_update = tied & Q(wallet_user__updated_at=wallet.updated_at)
        ahead = (
            Q(wallet_user__karma__gt=wallet.karma)
            | (tied & Q(wallet_user__updated_at__gt=wallet.updated_at))
            | (same_update & Q(wallet_user__created_at__lt=wallet.created_at))
            | (same_update & Q(wallet_user__created_at=wallet.created_at, pk__lt=user.pk))
        )
    return 1 + students.filter(ahead).count()
