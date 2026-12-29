"""Campus Score board: colleges ranked by student karma and approved campus work.

    Campus Score = student karma / 1000 * 0.60 + campus points

Campus points are the LC, Mument, IP and CVP awards in campus_points_ledger that
have not been revoked. A month or year is an IST calendar period. A "student" is
a verified, non-alumni, non-suspended member of the college with an active,
verified Student role.
"""
import datetime
from decimal import ROUND_HALF_UP, Decimal

import pytz
from django.core.cache import cache
from django.db import connections, router, transaction
from django.db.models import Count, Exists, Min, OuterRef, Q, Sum

from api.dashboard.campus.campus_score.cache import clear_leaderboard_cache, leaderboard_key
from db.campus_submission import CampusMonthlyKarma, CampusPointsLedger, CampusSubmission
from db.intern import InternKarmaActivityLog
from db.organization import Organization, UserOrganizationLink
from db.task import KarmaActivityLog, Wallet
from db.user import Role, User, UserRoleLink
from utils.types import OrganizationType, RoleType
from utils.utils import DateTimeUtils

IST = pytz.timezone("Asia/Kolkata")
KARMA_WEIGHT = Decimal("0.60")
KARMA_UNIT = Decimal(1000)
BATCH_SIZE = 500

SubmissionType = CampusSubmission.SubmissionType
EntryType = CampusPointsLedger.EntryType
NO_POINTS = {"lc_count": 0, "mument_count": 0, "ip_count": 0, "cvp_count": 0, "campus_points": 0}


def next_month(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def previous_month(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def current_month():
    today = DateTimeUtils.get_ist_today()
    return today.year, today.month


def period_range(year, month=None):
    """[start, end) of an IST month, or of a whole year, as UTC datetimes."""
    def start_of(y, m):
        return IST.localize(datetime.datetime(y, m, 1)).astimezone(pytz.utc)

    if month is None:
        return start_of(year, 1), start_of(year + 1, 1)
    return start_of(year, month), start_of(*next_month(year, month))


def first_month():
    """(year, month) of the oldest data: the first award or the first stored
    karma row. The current month when there is neither."""
    months = [current_month()]
    first_award = CampusPointsLedger.objects.filter(entry_type=EntryType.AWARD).aggregate(
        first=Min("created_at"))["first"]
    if first_award:
        day = first_award.astimezone(IST)
        months.append((day.year, day.month))
    oldest_karma = CampusMonthlyKarma.objects.order_by("year", "month").values_list("year", "month").first()
    if oldest_karma:
        months.append(tuple(oldest_karma))
    return min(months)


def _student_pairs():
    """SQL and params for the (org_id, user_id) pairs that count. DISTINCT,
    because duplicate membership rows must not count a student's karma twice."""
    sql = (
        f"SELECT DISTINCT uol.org_id, uol.user_id "
        f"FROM {UserOrganizationLink._meta.db_table} uol "
        # Suspended users are left out, as User.objects does for the student boards.
        f"JOIN {User._meta.db_table} u ON u.id = uol.user_id "
        f"AND u.suspended_at IS NULL AND u.suspended_by IS NULL "
        f"JOIN {Organization._meta.db_table} o ON o.id = uol.org_id AND o.org_type = %s "
        f"JOIN {UserRoleLink._meta.db_table} rl ON rl.user_id = uol.user_id "
        f"AND rl.verified = %s AND rl.is_active = %s "
        f"JOIN {Role._meta.db_table} r ON r.id = rl.role_id AND r.title = %s "
        f"WHERE uol.verified = %s AND (uol.is_alumni IS NULL OR uol.is_alumni = %s)"
    )
    return sql, [OrganizationType.COLLEGE.value, True, True, RoleType.STUDENT.value, True, False]


def _totals_by_org(sql, params, connection):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return {org_id: int(total) for org_id, total in cursor.fetchall()}


def overall_student_karma():
    """{org_id: wallet karma of its students}, for organization.cached_student_karma."""
    pairs, params = _student_pairs()
    sql = (
        f"SELECT s.org_id, COALESCE(SUM(w.karma), 0) FROM ({pairs}) s "
        f"LEFT JOIN {Wallet._meta.db_table} w ON w.user_id = s.user_id "
        f"GROUP BY s.org_id"
    )
    return _totals_by_org(sql, params, connections[router.db_for_read(UserOrganizationLink)])


def refresh_cached_student_karma():
    """Store overall_student_karma() in organization.cached_student_karma and
    drop the overall board if anything changed. Returns the rows written."""
    totals = overall_student_karma()
    changed = []
    for org in Organization.objects.only("id", "cached_student_karma").iterator():
        karma = totals.get(org.id, 0)
        if org.cached_student_karma != karma:
            org.cached_student_karma = karma
            changed.append(org)
    if changed:
        Organization.objects.bulk_update(changed, ["cached_student_karma"], batch_size=BATCH_SIZE)
        cache.delete(leaderboard_key())
    return len(changed)


def monthly_student_karma(year, month):
    """{org_id: karma its students earned in the month}: approved task karma
    plus intern karma."""
    connection = connections[router.db_for_read(UserOrganizationLink)]
    start, end = (connection.ops.adapt_datetimefield_value(moment) for moment in period_range(year, month))
    pairs, pair_params = _student_pairs()
    sql = (
        f"SELECT s.org_id, SUM(a.karma) FROM ({pairs}) s "
        f"JOIN (SELECT x.user_id, SUM(x.karma) AS karma FROM ("
        f"SELECT user_id, karma FROM {KarmaActivityLog._meta.db_table} "
        f"WHERE appraiser_approved = %s AND created_at >= %s AND created_at < %s "
        f"UNION ALL "
        f"SELECT user_id, karma FROM {InternKarmaActivityLog._meta.db_table} "
        f"WHERE created_at >= %s AND created_at < %s"
        f") x GROUP BY x.user_id) a ON a.user_id = s.user_id "
        f"GROUP BY s.org_id"
    )
    return _totals_by_org(sql, [*pair_params, True, start, end, start, end], connection)


def rebuild_month(year, month):
    """Replace the stored karma of one month and drop the boards that use it.
    Returns the number of colleges written."""
    karma = monthly_student_karma(year, month)
    with transaction.atomic(using=router.db_for_write(CampusMonthlyKarma)):
        CampusMonthlyKarma.objects.filter(year=year, month=month).delete()
        CampusMonthlyKarma.objects.bulk_create(
            [
                CampusMonthlyKarma(org_id=org_id, year=year, month=month, student_karma=total)
                for org_id, total in karma.items()
            ],
            batch_size=BATCH_SIZE,
        )
    clear_leaderboard_cache(year, month)
    return len(karma)


def campus_points(year=None, month=None):
    """{org_id: counts and points} of the awards in the period. A revoked award
    is left out of the period it was awarded in."""
    reversal = CampusPointsLedger.objects.filter(
        submission_id=OuterRef("submission_id"), entry_type=EntryType.REVERSAL)
    awards = CampusPointsLedger.objects.filter(~Exists(reversal), entry_type=EntryType.AWARD)
    if year is not None:
        start, end = period_range(year, month)
        awards = awards.filter(created_at__gte=start, created_at__lt=end)

    rows = awards.values("org_id").annotate(
        lc_count=Count("id", filter=Q(submission_type=SubmissionType.LC)),
        mument_count=Count("id", filter=Q(submission_type=SubmissionType.MUMENT)),
        ip_count=Count("id", filter=Q(submission_type=SubmissionType.IP)),
        cvp_count=Count("id", filter=Q(submission_type=SubmissionType.CVP)),
        campus_points=Sum("points"),
    ).order_by()
    return {row.pop("org_id"): row for row in rows}


def campus_score_board(year=None, month=None):
    """Colleges with a score above zero, best first. Ties go to the college with
    more campus points, then by id. No arguments gives the overall board."""
    points = campus_points(year, month)
    colleges = Organization.objects.filter(org_type=OrganizationType.COLLEGE.value)

    if year is None:
        karma = None
        colleges = colleges.filter(Q(cached_student_karma__gt=0) | Q(id__in=list(points)))
    else:
        stored = CampusMonthlyKarma.objects.filter(year=year)
        if month is not None:
            stored = stored.filter(month=month)
        karma = dict(
            stored.values("org_id").annotate(total=Sum("student_karma")).order_by()
            .values_list("org_id", "total")
        )
        colleges = colleges.filter(id__in=list(set(points) | set(karma)))

    scored = []
    for college in colleges.values("id", "code", "title", "cached_student_karma"):
        overall_karma = college.pop("cached_student_karma")
        student_karma = overall_karma if karma is None else int(karma.get(college["id"], 0))
        earned = points.get(college["id"], NO_POINTS)
        karma_score = Decimal(student_karma) * KARMA_WEIGHT / KARMA_UNIT
        total = karma_score + earned["campus_points"]
        if total > 0:
            row = {
                **college,
                "student_karma": student_karma,
                "karma_score": _two_places(karma_score),
                **earned,
                "total_score": _two_places(total),
            }
            scored.append(((-total, -earned["campus_points"], college["id"]), row))

    return [row for _, row in sorted(scored, key=lambda item: item[0])]


def _two_places(value):
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
