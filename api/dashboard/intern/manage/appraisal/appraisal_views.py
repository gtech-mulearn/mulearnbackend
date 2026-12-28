from django.db import transaction
from django.db.models import Count
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework.views import APIView

from api.dashboard.intern.manage.tasks.tasks_views import read_note
from db.intern import InternTask, InternTaskAppraisal
from db.user import User
from utils.intern_permissions import user_ref
from utils.intern_task_appraisal import (
    GOOD, PENDING, REASON_MAX_LENGTH, AppraisalError, AppraisalForbidden, approve, complexity_change, return_to_lead, revert,
)
from utils.intern_task_complexity import LEVELS
from utils.intern_task_karma import overdue_before
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.types import (
    InternAppraisalRecordStatus, InternLateReasonStatus, InternTaskAppraisalStatus, InternTaskRating, RoleType,
)
from utils.utils import CommonUtils
from .serializers import InternAppraisalTaskSerializer, queue_context, week_bounds

# Admins see the queue and can revert; only an Appraiser gives karma.
READ_ROLES = [RoleType.APPRAISER.value, RoleType.ADMIN.value]
BULK_LIMIT = 100
PERIOD_PARAMS = (("year", 2000, 2100), ("month", 1, 12), ("week", 1, 5))


def _bad(message):
    return CustomResponse(general_message=message).get_failure_response()


def _refused(error):
    """403 when this person may not appraise the task, 400 for anything else."""
    response = CustomResponse(general_message=str(error))
    if isinstance(error, AppraisalForbidden):
        return response.get_unauthorized_response()
    return response.get_failure_response()


def _choice(data, field, allowed, required=False):
    """(value or None, error) for a field that must be one of `allowed`."""
    value = data.get(field) or None
    if value is None:
        return None, f"{field} is required." if required else None
    if value not in allowed:
        return None, f"{field} must be one of {', '.join(allowed)}."
    return value, None


def _period(request, names=("year", "month", "week")):
    """({name: number or None}, error): a week needs its month and a month its year."""
    values = {}
    for name, low, high in PERIOD_PARAMS:
        raw = request.query_params.get(name) if name in names else None
        if not raw:
            values[name] = None
            continue
        if not raw.isdecimal() or not low <= int(raw) <= high:
            return None, f"Invalid {name}. Use a number from {low} to {high}."
        values[name] = int(raw)
    if values["month"] and not values["year"]:
        return None, "Add a year to filter by month."
    if values["week"] and not values["month"]:
        return None, "Add a month to filter by week."
    return values, None


class InternAppraisalQueueAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(READ_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Verified intern tasks waiting for appraisal, oldest submission first (`status=APPROVED` "
            "lists the appraised ones). Every team, including tasks of people who have since left. "
            "`search` matches the title, name, muid and team. `flags` say why a task needs a closer "
            "look; bulk approve skips flagged tasks. `week_total` is the intern's whole week, for "
            "information. Appraiser: read and appraise. Admin: read."
        ),
        parameters=[
            OpenApiParameter(name='status', description='PENDING (default) or APPROVED', required=False, type=str),
            OpenApiParameter(name='team_id', description='One team', required=False, type=str),
            OpenApiParameter(name='muid', description='One intern (exact)', required=False, type=str),
            OpenApiParameter(name='year', description='Year of the first submission', required=False, type=int),
            OpenApiParameter(name='month', description='1-12, with year', required=False, type=int),
            OpenApiParameter(name='week', description='1-5, with year and month', required=False, type=int),
        ],
        responses={200: InternAppraisalTaskSerializer(many=True)},
    )
    def get(self, request):
        status = request.query_params.get('status') or PENDING
        if status not in (PENDING, InternTaskAppraisalStatus.APPROVED.value):
            return _bad("status must be PENDING or APPROVED.")
        period, error = _period(request)
        if error:
            return _bad(error)

        tasks = InternTask.objects.filter(appraisal_status=status).select_related(
            'assigned_to', 'team', 'verified_by'
        ).order_by('submitted_at', 'id')
        if period['year']:
            bounds = week_bounds(period['year'], period['month'], period['week'])
            if bounds is None:
                return _bad("That month has no week 5.")
            tasks = tasks.filter(submitted_at__gte=bounds[0], submitted_at__lt=bounds[1])
        if team_id := request.query_params.get('team_id'):
            tasks = tasks.filter(team_id=team_id)
        if muid := request.query_params.get('muid'):
            tasks = tasks.filter(assigned_to__muid=muid)

        paginated = CommonUtils.get_paginated_queryset(
            tasks, request,
            ['title', 'assigned_to__full_name', 'assigned_to__muid', 'team__name'],
            {'submitted_at': 'submitted_at', 'deadline': 'deadline', 'title': 'title'},
        )
        page = list(paginated['queryset'])
        context = queue_context(
            page, JWTUtils.fetch_user_id(request),
            can_appraise=RoleType.APPRAISER.value in JWTUtils.fetch_role(request),
        )
        return CustomResponse(response={
            "data": InternAppraisalTaskSerializer(page, many=True, context=context).data,
            "pagination": paginated['pagination'],
        }).get_success_response()


class InternAppraisalApproveAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.APPRAISER.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Approve a verified task and credit its karma. Body: `rating` (required), and to adjust "
            "what the Lead set: `complexity`, `late_reason_status`. Changing the complexity or the "
            "late decision, or giving another rating than the Lead suggested, needs a `reason` and "
            "notifies the Lead. A task without a questionnaire needs `complexity`. Not for a task you "
            "verified or your own."
        ),
        responses={200: OpenApiResponse(description="Karma credited, with how it was worked out.")},
    )
    def post(self, request, task_id):
        rating, error = _choice(request.data, 'rating', InternTaskRating.get_all_values(), required=True)
        if error:
            return _bad(error)
        complexity, error = _choice(request.data, 'complexity', LEVELS)
        if error:
            return _bad(error)
        decision, error = _choice(request.data, 'late_reason_status', InternLateReasonStatus.get_all_values())
        if error:
            return _bad(error)
        reason, error = read_note(request.data, 'reason', max_length=REASON_MAX_LENGTH)
        if error:
            return _bad(error)

        try:
            with transaction.atomic():
                row = approve(
                    task_id, JWTUtils.fetch_user_id(request), rating, complexity=complexity,
                    late_reason_status=decision, reason=reason,
                )
        except AppraisalError as error:
            return _refused(error)
        return CustomResponse(
            general_message=f"Task appraised. {row.karma} karma credited.",
            response={
                "karma": row.karma, "complexity": row.complexity, "rating": row.rating,
                "days_late": row.days_late, "late_cut": row.late_cut, "is_adjusted": row.is_adjusted,
            },
        ).get_success_response()


class InternAppraisalReturnAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.APPRAISER.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Return a verified task to its Lead with a `note` (required). The Lead verifies it again "
            "or sends it back to the intern. No karma is given."
        ),
        responses={200: OpenApiResponse(description="Task returned to the Lead.")},
    )
    def post(self, request, task_id):
        note, error = read_note(request.data, 'note', required="Write a note telling the Lead what to check.")
        if error:
            return _bad(error)
        try:
            with transaction.atomic():
                return_to_lead(task_id, JWTUtils.fetch_user_id(request), note)
        except AppraisalError as error:
            return _refused(error)
        return CustomResponse(general_message="Task returned to the Lead.").get_success_response()


class InternAppraisalBulkApproveAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.APPRAISER.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            f"Approve up to {BULK_LIMIT} tasks as GOOD. Body: `task_ids`. Each task is approved on its "
            "own: those with flags, already appraised, or that you verified are skipped and listed with the reason."
        ),
        responses={200: OpenApiResponse(description="approved: [{task_id, karma}], skipped: [{task_id, reason}]")},
    )
    def post(self, request):
        task_ids = request.data.get('task_ids')
        if not isinstance(task_ids, list) or not task_ids or not all(isinstance(x, str) for x in task_ids):
            return _bad("task_ids must be a list of task ids.")
        task_ids = list(dict.fromkeys(task_ids))
        if len(task_ids) > BULK_LIMIT:
            return _bad(f"Approve at most {BULK_LIMIT} tasks at once.")

        user_id = JWTUtils.fetch_user_id(request)
        approved, skipped = [], []
        for task_id in task_ids:
            try:
                with transaction.atomic():
                    row = approve(task_id, user_id, GOOD, unflagged_only=True)
                approved.append({"task_id": task_id, "karma": row.karma})
            except AppraisalError as error:
                skipped.append({"task_id": task_id, "reason": str(error)})
        return CustomResponse(
            general_message=f"{len(approved)} approved, {len(skipped)} skipped.",
            response={"approved": approved, "skipped": skipped},
        ).get_success_response()


class InternAppraisalRevertAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Admin only: undo an approval with a `reason` (required). Exactly the karma it gave is "
            "taken back and the task waits for appraisal again."
        ),
        responses={200: OpenApiResponse(description="Appraisal reverted.")},
    )
    def post(self, request, task_id):
        reason, error = read_note(
            request.data, 'reason', required="Give a reason for reverting.", max_length=REASON_MAX_LENGTH
        )
        if error:
            return _bad(error)
        try:
            with transaction.atomic():
                taken = revert(task_id, JWTUtils.fetch_user_id(request), reason)
        except AppraisalError as error:
            return _refused(error)
        return CustomResponse(
            general_message=f"Appraisal reverted. {taken} karma taken back.", response={"karma_removed": taken}
        ).get_success_response()


class InternAppraisalLeadReportAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(READ_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "How often Appraisers changed what each Lead set: `appraised` tasks, how many were "
            "`adjusted` in any way, and how many had their complexity `raised` or `lowered`. "
            "Reverted appraisals don't count. Optional `year` and `month` of the submission."
        ),
        parameters=[
            OpenApiParameter(name='year', required=False, type=int),
            OpenApiParameter(name='month', required=False, type=int),
        ],
        responses={200: OpenApiResponse(description="One row per Lead, most adjusted first.")},
    )
    def get(self, request):
        period, error = _period(request, ("year", "month"))
        if error:
            return _bad(error)
        rows = InternTaskAppraisal.objects.filter(
            status=InternAppraisalRecordStatus.APPROVED.value, lead__isnull=False
        )
        if period['year']:
            rows = rows.filter(period_year=period['year'])
        if period['month']:
            rows = rows.filter(period_month=period['month'])

        report = {}
        for lead_id, before, after, adjusted, count in rows.values_list(
            'lead_id', 'lead_complexity', 'complexity', 'is_adjusted'
        ).annotate(Count('id')):
            row = report.setdefault(lead_id, {"appraised": 0, "adjusted": 0, "raised": 0, "lowered": 0})
            change = complexity_change(before, after)
            row["appraised"] += count
            row["adjusted"] += count if adjusted else 0
            row["raised"] += count if change > 0 else 0
            row["lowered"] += count if change < 0 else 0
        leads = User.every.in_bulk(list(report))
        data = [
            {"lead": user_ref(leads[lead_id]), **row} for lead_id, row in report.items() if lead_id in leads
        ]
        data.sort(key=lambda row: (-row["adjusted"], -row["appraised"], row["lead"]["full_name"] or ""))
        return CustomResponse(response=data).get_success_response()


class InternAppraisalOverdueCountAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(READ_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "For the badge: how many tasks wait for appraisal (`pending`) and how many of them are "
            "past the target of 3 days after their week ended (`overdue`)."
        ),
        responses={200: OpenApiResponse(description="pending and overdue")},
    )
    def get(self, request):
        pending = InternTask.objects.filter(appraisal_status=PENDING)
        return CustomResponse(response={
            "pending": pending.count(),
            "overdue": pending.filter(submitted_at__lt=overdue_before()).count(),
        }).get_success_response()
