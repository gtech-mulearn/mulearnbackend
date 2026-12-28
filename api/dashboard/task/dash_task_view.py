import json
import uuid
from datetime import timezone as dt_timezone
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils.dateparse import parse_datetime

from rest_framework import status
from rest_framework.views import APIView

from db.mentor import SystemActionLog
from db.organization import Organization, UserOrganizationLink
from db.task import Channel, InterestGroup, KarmaActivityLog, Level, TaskList, TaskType, UserIgLink
from db.user import User, UserMentor
from db.skill import Skill, TaskSkillLink
from utils.permission import CustomizePermission, JWTUtils, OptionalAuthentication, role_required
from utils.response import CustomResponse
from utils.task_verification import (
    build_task_snapshot,
    get_user_cluster_lead_categories,
    has_any_ig_lead_role,
    ig_lead_submission_exists,
    ig_lead_task_filter_q,
    is_admin_user,
    is_ig_lead_submitted_task,
    log_task_action,
    notify_task_submitter,
)
from utils.types import Events, OrganizationType, RoleType
from utils.utils import CommonUtils, DateTimeUtils, ImportCSV
from .dash_task_serializer import (
    TaskAdminApprovalSerializer,
    TaskImportSerializer,
    TaskListPublicSerializer,
    TaskListSerializer,
    TaskModifySerializer,
    TaskTypeCreateUpdateSerializer,
    TasktypeSerializer,
)

from openpyxl import load_workbook
from io import BytesIO
from django.http import FileResponse
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse, OpenApiParameter
from drf_spectacular.openapi import OpenApiTypes
from rest_framework import serializers as s
from utils.schema_utils import CustomResponseSerializer
from utils.public_endpoint import public_endpoint


# search_fields/sort_fields shared by TaskListAPI, TaskActiveListAPI, TaskInactiveListAPI,
# and TaskListCSV — kept in one place so all four stay in sync.
TASK_SEARCH_FIELDS = [
    "hashtag",
    "title",
    "description",
    "karma",
    "channel__name",
    "type__title",
    "active",
    "variable_karma",
    "usage_count",
    "level__name",
    "org__title",
    "ig__name",
    "event",
    "updated_at",
    "updated_by__full_name",
    "created_by__full_name",
    "created_at",
]

# Guards against a worker being tied up by an unbounded CSV export or an oversized
# bulk-import upload. Not pagination — CSV export and import stay unpaginated by
# design (matching sibling CSV endpoints elsewhere in the codebase); these are hard
# ceilings, adjustable if the team wants a different number.
MAX_CSV_EXPORT_ROWS = 10000
MAX_IMPORT_ROWS = 5000

TASK_SORT_FIELDS = {
    "hashtag": "hashtag",
    "title": "title",
    "description": "description",
    "karma": "karma",
    "channels": "channel__name",
    "type": "type__title",
    "active": "active",
    "variable_karma": "variable_karma",
    "usage_count": "usage_count",
    "level": "level__name",
    "org": "org__title",
    "ig": "ig__name",
    "event": "event",
    "updated_at": "updated_at",
    "updated_by": "updated_by__full_name",
    "created_by": "created_by__full_name",
    "created_at": "created_at",
}


def _build_task_queryset(active_filter=None):
    """Base TaskList queryset shared by TaskListAPI/TaskActiveListAPI/TaskInactiveListAPI/TaskListCSV.

    active_filter: True/False to restrict to active/inactive tasks, or None for no filter.

    Always excludes is_deleted=True. `is_deleted` is a separate soft-delete flag
    from `active` (company task self-deletion, api/dashboard/company/task_views.py,
    sets is_deleted without touching active), so filtering on active alone lets a
    deleted task keep appearing here — in either the active or inactive list,
    indistinguishable from a real one, since TaskListSerializer doesn't expose
    is_deleted at all.
    """
    qs = TaskList.objects.select_related(
        "created_by", "updated_by", "channel", "type", "level", "ig", "org", "requested_by"
    ).prefetch_related(
        "skill_links__skill"
    ).filter(is_deleted=False)
    if active_filter is not None:
        qs = qs.filter(active=active_filter)
    return qs


def _with_gainer_counts(tasks):
    """
    Set total_karma_gainers_count (approved karma log rows per task, which
    TaskListSerializer shows) on each task, with one grouped query for all of
    them. This used to be a COUNT annotation joined into the list query, which
    grouped every task's karma log rows on every request, and made the
    paginator's count() wrap the whole grouped query.
    """
    tasks = list(tasks)
    counts = dict(
        KarmaActivityLog.objects.filter(
            task_id__in=[task.id for task in tasks], appraiser_approved=True
        )
        .order_by()
        .values_list("task_id")
        .annotate(n=Count("id"))
    ) if tasks else {}
    for task in tasks:
        task.total_karma_gainers_count = counts.get(task.id, 0)
    return tasks


def _apply_task_source_filter(task_queryset, task_source):
    """task_source branching shared by TaskListAPI/TaskActiveListAPI/TaskInactiveListAPI."""
    ig_lead_log_exists = ig_lead_submission_exists()
    if task_source == "company":
        task_queryset = task_queryset.filter(
            requested_by__isnull=False,
            requested_by__company_profile__isnull=False,
        ).exclude(ig_lead_log_exists)
    elif task_source == "ig_mentor":
        from db.user import MentorScopeGrant, MentorApplication
        ig_mentor_user_ids = MentorScopeGrant.objects.filter(
            scope_type=MentorScopeGrant.ScopeType.IG_MENTOR, is_active=True,
            application__status=MentorApplication.Status.APPROVED,
            application__user__mentor_profile__is_active=True,
        ).values_list('application__user_id', flat=True)
        task_queryset = task_queryset.filter(
            requested_by__isnull=False,
            requested_by_id__in=ig_mentor_user_ids,
        ).exclude(ig_lead_log_exists).distinct()
    elif task_source == "campus_mentor":
        from db.user import MentorScopeGrant, MentorApplication
        campus_mentor_user_ids = MentorScopeGrant.objects.filter(
            scope_type=MentorScopeGrant.ScopeType.CAMPUS_MENTOR, is_active=True,
            application__status=MentorApplication.Status.APPROVED,
            application__user__mentor_profile__is_active=True,
        ).values_list('application__user_id', flat=True)
        task_queryset = task_queryset.filter(
            requested_by__isnull=False,
            requested_by_id__in=campus_mentor_user_ids,
        ).exclude(ig_lead_log_exists).distinct()
    elif task_source == "ig_lead":
        task_queryset = task_queryset.filter(ig_lead_task_filter_q())
    elif task_source == "platform":
        task_queryset = task_queryset.filter(requested_by__isnull=True)
    return task_queryset


def _parse_skill_ids(raw, default):
    """Parse the skill_ids form field (JSON-encoded string, or already a list).

    default is returned on missing/invalid input — callers pass a different default
    for create ([], skip skill-link write) vs update (None, means "leave unchanged").
    """
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default
    return raw


def _save_task_skills(task_id, skill_ids, user_id):
    """Replace a task's skill links. Shared by TaskListAPI.post and TaskAPI.put."""
    TaskSkillLink.objects.filter(task_id=task_id).delete()
    valid_skill_ids = Skill.objects.filter(
        id__in=skill_ids, is_active=True
    ).values_list("id", flat=True)
    TaskSkillLink.objects.bulk_create([
        TaskSkillLink(id=str(uuid.uuid4()), task_id=task_id, skill_id=sid, created_by_id=user_id)
        for sid in valid_skill_ids
    ])


# Deliberately NOT cached (was, briefly, cache-aside with a fixed TTL — dropped
# after review): the write side for these 5 reference types is scattered and
# inconsistent — TaskType is same-file, Channel has one CRUD class, IG has 5+
# separate mutating endpoints, Organization has 6+ (create/update/delete, merge,
# verify, transfer, bulk import) across a 900-line file in another domain, and
# Level has no API write path at all (edited directly in the DB). Wiring
# correct invalidation means finding and hooking every one of those scattered
# mutation points; missing even one silently reintroduces the exact staleness
# bug a TTL alone produced (up to 5 minutes of stale dropdown/template data
# after an admin edit). Per CLAUDE.md's own caching guidance ("cache-aside,
# not cache-and-hope"), uncached-but-correct beats cached-but-sometimes-stale
# here — these are small tables, so the query cost of staying uncached is low.
_TASK_REFERENCE_DATA_KEYS = {"levels", "channels", "types", "igs", "orgs"}


def _fetch_task_reference_data(keys=None):
    """Level/Channel/TaskType/InterestGroup/Organization data, shared by the 5
    dropdown views and TaskBaseTemplateAPI — previously each fetched this
    independently (3 separate implementations of the same 5 queries).

    keys: which of {"levels","channels","types","igs","orgs"} to fetch — each
    single-purpose dropdown view passes only its own key, so e.g.
    ChannelDropdownAPI runs one query, not five. Omit (or pass None) to fetch
    all five, which is what TaskBaseTemplateAPI needs since its Excel sheet
    has a column for each.
    """
    keys = _TASK_REFERENCE_DATA_KEYS if keys is None else set(keys)
    result = {}
    if "levels" in keys:
        result["levels"] = list(Level.objects.values("id", "name", "level_order").order_by("level_order"))
    if "channels" in keys:
        result["channels"] = list(Channel.objects.values("id", "name"))
    if "types" in keys:
        result["types"] = list(TaskType.objects.values("id", "title"))
    if "igs" in keys:
        result["igs"] = list(InterestGroup.objects.values("id", "name"))
    if "orgs" in keys:
        # both "title" (dropdown display) and "code" (excel template/import
        # natural key — import resolves orgs by code, not title) are needed by
        # different consumers of this same reference set.
        result["orgs"] = list(Organization.objects.values("id", "title", "code"))
    return result


@public_endpoint(reason="Public task list (logged-in users get their status, checked in code)")
class TaskPublicListAPI(APIView):
    authentication_classes = [OptionalAuthentication]

    @extend_schema(
        tags=['Dashboard - Task'],
        description=(
            "Retrieve active tasks grouped into three journey sections, available to "
            "both authenticated and unauthenticated callers: "
            "'start_journey' (generic, level-ordered tasks — excludes IG, intern and event tasks), "
            "'become_expert' (the caller's IG task(s) plus company-submitted tasks, level-ordered), "
            "'events' (event-linked tasks visible to the caller). "
            "Unauthenticated callers see global-scope events and company/global tasks only."
        ),
        parameters=[
            OpenApiParameter(
                "ig_id",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Override which Interest Group's tasks appear under become_expert. "
                    "Defaults to every IG the caller actively belongs to. Works for "
                    "unauthenticated callers too (any IG can be previewed)."
                ),
            ),
        ],
        responses={200: inline_serializer("TaskPublicListResponse", fields={
            "start_journey": s.ListField(child=s.DictField()),
            "become_expert": s.ListField(child=s.DictField()),
            "events": s.ListField(child=s.DictField()),
        })},
    )
    def get(self, request):
        # Local imports to avoid circular import issues
        from api.dashboard.events.public_views import _get_viewer_id, _build_scope_filter
        from api.dashboard.events.serializers import get_live_events
        from db.events import Event
        from db.user import UserRoleLink
        from db.task import KarmaActivityLog

        base_queryset = TaskList.objects.select_related(
            "channel", "type", "level", "ig", "org", "event_fk",
            "requested_by", "requested_by__company_profile",
        ).filter(active=True, is_deleted=False)

        # --- Visibility filtering ---
        # Determine which orgs/IGs the current user belongs to (if authenticated).
        # Unauthenticated users can only see global tasks and company tasks.
        campus_org_types = [OrganizationType.COLLEGE.value, OrganizationType.SCHOOL.value]
        is_authenticated = JWTUtils.is_logged_in(request)

        if is_authenticated:
            user_id = JWTUtils.fetch_user_id(request)

            learner_org_ids = list(
                UserOrganizationLink.objects.filter(
                    user_id=user_id,
                    verified=True,
                    org__org_type__in=campus_org_types,
                ).values_list("org_id", flat=True)
            )

            # Org visibility rule:
            #   - No org set (global task)                → visible to all
            #   - Org is a Company                        → visible to all
            #   - Org is a Campus (College/School)        → only learners of that campus
            org_filter = (
                Q(org__isnull=True)
                | Q(org__org_type=OrganizationType.COMPANY.value)
                | Q(org__org_type__in=campus_org_types, org_id__in=learner_org_ids)
            )

            member_ig_ids = list(
                UserIgLink.objects.filter(
                    user_id=user_id,
                    is_active=True,
                ).values_list("ig_id", flat=True)
            )

            # Tasks the caller has already been awarded karma for.
            completed_task_ids = set(
                KarmaActivityLog.objects.filter(
                    user_id=user_id, appraiser_approved=True
                ).values_list("task_id", flat=True).distinct()
            )
        else:
            # Unauthenticated: global + company tasks only
            org_filter = Q(org__isnull=True) | Q(org__org_type=OrganizationType.COMPANY.value)
            member_ig_ids = []
            completed_task_ids = set()

        # ---------- start_journey: generic, level-ordered tasks ----------
        # No IG, no event, and not an "intern" task (same convention used by
        # get_karma_breakdown: hashtag prefix or an active Intern/Intern Lead creator role).
        is_intern_creator = Exists(
            UserRoleLink.objects.filter(
                user=OuterRef("requested_by"),
                role__title__in=[RoleType.INTERN.value, RoleType.INTERN_LEAD.value],
                is_active=True,
            )
        )
        start_journey_qs = (
            base_queryset.filter(event_fk__isnull=True, ig__isnull=True)
            .filter(org_filter)
            .annotate(is_intern_creator=is_intern_creator)
            .exclude(hashtag__startswith="#intern-")
            .exclude(is_intern_creator=True)
            .order_by("level__level_order", "title")
        )

        # ---------- become_expert: caller's IG task(s) + company tasks ----------
        # Available to unauthenticated callers too (company tasks + any IG
        # previewed via ig_id); member_ig_ids is only populated when logged in.
        ig_id_param = request.query_params.get("ig_id")
        target_ig_ids = [ig_id_param] if ig_id_param else member_ig_ids

        become_expert_filter = Q(
            requested_by__isnull=False,
            requested_by__company_profile__isnull=False,
        )
        if target_ig_ids:
            become_expert_filter |= Q(ig_id__in=target_ig_ids)

        become_expert_qs = (
            base_queryset.filter(event_fk__isnull=True)
            .filter(become_expert_filter)
            .order_by("level__level_order", "title")
            .distinct()
        )
        serializer_context = {"completed_task_ids": completed_task_ids}
        become_expert_data = TaskListPublicSerializer(
            become_expert_qs, many=True, context=serializer_context
        ).data

        # ---------- events: event-linked tasks visible to the caller ----------
        # _get_viewer_id/_build_scope_filter already degrade gracefully to
        # global-scope-only visibility when the caller is unauthenticated.
        viewer_id = _get_viewer_id(request)
        scope_filter = _build_scope_filter(viewer_id)
        accessible_event_ids = list(
            get_live_events()
            .filter(
                scope_filter,
                status__in=[Event.Status.PUBLISHED, Event.Status.ONGOING],
            )
            .values_list("id", flat=True)
        )
        events_qs = base_queryset.filter(
            event_fk__isnull=False,
            event_fk_id__in=accessible_event_ids,
        ).order_by("event_fk__title", "title")
        events_data = TaskListPublicSerializer(
            events_qs, many=True, context=serializer_context
        ).data

        return CustomResponse(
            response={
                "start_journey": TaskListPublicSerializer(
                    start_journey_qs, many=True, context=serializer_context
                ).data,
                "become_expert": become_expert_data,
                "events": events_data,
            }
        ).get_success_response()


class TaskListAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Retrieve Task List.",
        parameters=[
            OpenApiParameter(
                "task_source",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                required=False,
                enum=["company", "ig_mentor", "campus_mentor", "ig_lead", "platform"],
                description=(
                    "Filter tasks by creator type: "
                    "'company' = tasks submitted by a verified company user, "
                    "'ig_mentor' = tasks submitted by an approved IG mentor, "
                    "'campus_mentor' = tasks submitted by an approved campus mentor, "
                    "'ig_lead' = tasks submitted by an IG Lead, "
                    "'platform' = tasks created by platform admins."
                ),
            ),
        ],
        responses={200: inline_serializer("TaskListResponse", fields={
            "data": s.ListField(child=s.DictField()),
            "pagination": s.DictField(),
        })},
    )
    def get(self, request):
        task_queryset = _build_task_queryset()
        task_queryset = _apply_task_source_filter(task_queryset, request.query_params.get("task_source"))

        task_queryset = task_queryset.order_by("-created_at", "pk")

        paginated_queryset = CommonUtils.get_paginated_queryset(
            task_queryset,
            request,
            search_fields=TASK_SEARCH_FIELDS,
            sort_fields=TASK_SORT_FIELDS,
        )

        task_serializer_data = TaskListSerializer(
            _with_gainer_counts(paginated_queryset.get("queryset")), many=True
        ).data

        return CustomResponse().paginated_response(
            data=task_serializer_data,
            pagination=paginated_queryset.get("pagination"),
        )

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Create Task List.",
        request=TaskModifySerializer,
        responses={200: OpenApiResponse(description="Task Created Successfully")},
    )
    def post(self, request):  # create
        user_id = JWTUtils.fetch_user_id(request)

        mutable_data = request.data.copy()  # Create a mutable copy of request.data
        mutable_data["created_by"] = user_id
        mutable_data["updated_by"] = user_id

        # Extract skill_ids before serializer processing
        skill_ids = _parse_skill_ids(mutable_data.pop("skill_ids", None), default=[])

        serializer = TaskModifySerializer(data=mutable_data, context={"request": request})

        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()

        event_fk_id = serializer.validated_data.get("event_fk_id")
        if event_fk_id and not _is_event_accessible(request, event_fk_id):
            return CustomResponse(
                message={"event_id": ["Selected event does not exist or is not accessible."]}
            ).get_failure_response()

        with transaction.atomic():
            task = serializer.save()

            # Handle skill links
            if skill_ids:
                _save_task_skills(task.id, skill_ids, user_id)

            actor_user = User.every.filter(id=user_id).first()
            if actor_user:
                log_task_action(
                    action_type=SystemActionLog.ActionType.TASK_CREATE.value,
                    task=task,
                    actor_user=actor_user,
                    subject_user=actor_user,
                    old_data=None,
                    new_data=build_task_snapshot(task, submission_source="platform"),
                    remarks="Task created by platform staff",
                )

        return CustomResponse(
            general_message="Task Created Successfully"
        ).get_success_response()


class TaskAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Retrieve Task.",
        responses={200: TaskModifySerializer},
    )
    def get(self, request, task_id):
        try:
            task_queryset = TaskList.objects.get(pk=task_id, is_deleted=False)
        except TaskList.DoesNotExist:
            return CustomResponse(
                general_message="Task not found."
            ).get_failure_response(status_code=404, http_status_code=status.HTTP_404_NOT_FOUND)

        task_serializer = TaskModifySerializer(task_queryset, many=False)
        return CustomResponse(response=task_serializer.data).get_success_response()

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Task'], description="Update Task.",
        responses={200: TaskModifySerializer},
    )
    def put(self, request, task_id):  # edit

        user_id = JWTUtils.fetch_user_id(request)
        mutable_data = request.data.copy()  # Create a mutable copy of request.data
        mutable_data["updated_by"] = user_id

        # Extract skill_ids before serializer processing
        skill_ids = _parse_skill_ids(mutable_data.pop("skill_ids", None), default=None)

        with transaction.atomic():
            task = (
                TaskList.objects
                .select_for_update()
                .select_related("ig", "requested_by")
                .filter(pk=task_id, is_deleted=False)
                .first()
            )
            if not task:
                return CustomResponse(
                    general_message="Task not found."
                ).get_failure_response(status_code=404, http_status_code=status.HTTP_404_NOT_FOUND)

            serializer = TaskModifySerializer(
                task, data=mutable_data, partial=True, context={"request": request}
            )

            if not serializer.is_valid():
                return CustomResponse(message=serializer.errors).get_failure_response()

            if "event_fk_id" in serializer.validated_data:
                event_fk_id = serializer.validated_data.get("event_fk_id")
                if event_fk_id and not _is_event_accessible(request, event_fk_id):
                    return CustomResponse(
                        message={"event_id": ["Selected event does not exist or is not accessible."]}
                    ).get_failure_response()

            if (
                serializer.validated_data.get("active") is True
                and is_ig_lead_submitted_task(task)
                and task.approval_status != "approved"
            ):
                return CustomResponse(
                    general_message="Pending or unapproved IG Lead tasks cannot be activated outside verification."
                ).get_failure_response()

            old_data = build_task_snapshot(task)
            task = serializer.save()

            # Handle skill links if provided
            if skill_ids is not None:
                _save_task_skills(task_id, skill_ids, user_id)

            actor_user = User.every.filter(id=user_id).first()
            if actor_user:
                log_task_action(
                    action_type=SystemActionLog.ActionType.TASK_UPDATE.value,
                    task=task,
                    actor_user=actor_user,
                    subject_user=task.requested_by or actor_user,
                    old_data=old_data,
                    new_data=build_task_snapshot(task),
                    remarks="Task updated via Dashboard Task API",
                )

        return CustomResponse(general_message=serializer.data).get_success_response()

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Task'], description="Delete Task.",
        responses={200: TaskModifySerializer},
    )
    def delete(self, request, task_id):  # soft delete
        user_id = JWTUtils.fetch_user_id(request)
        actor_user = User.every.filter(id=user_id).first()
        now = DateTimeUtils.get_current_utc_time()

        with transaction.atomic():
            task = (
                TaskList.objects
                .select_for_update()
                .select_related("ig", "requested_by")
                .filter(id=task_id, is_deleted=False)
                .first()
            )
            if not task:
                return CustomResponse(
                    general_message="Task not found."
                ).get_failure_response(status_code=404, http_status_code=status.HTTP_404_NOT_FOUND)

            old_data = build_task_snapshot(task)
            task.is_deleted = True
            task.active = False
            task.deleted_at = now
            task.deleted_by = actor_user
            if actor_user:
                task.updated_by = actor_user
            task.save(
                update_fields=[
                    "is_deleted",
                    "active",
                    "deleted_at",
                    "deleted_by",
                    "updated_by",
                    "updated_at",
                ]
            )
            if actor_user:
                log_task_action(
                    action_type=SystemActionLog.ActionType.TASK_DELETE.value,
                    task=task,
                    actor_user=actor_user,
                    subject_user=task.requested_by or actor_user,
                    old_data=old_data,
                    new_data=build_task_snapshot(task),
                    remarks="Task soft-deleted by staff",
                )

        if actor_user and task.requested_by_id and str(task.requested_by_id) != str(actor_user.id):
            notify_task_submitter(
                task=task,
                actor_user=actor_user,
                title="Task Deleted",
                description=f'Your task "{task.title}" was deleted by {actor_user.full_name}.',
                button="View",
                url="/dashboard/ig/tasks/" if is_ig_lead_submitted_task(task) else None,
            )

        return CustomResponse(
            general_message="Task deleted successfully"
        ).get_success_response()


class TaskActiveListAPI(APIView):
    """GET /dashboard/task/active/ — tasks with active=True, paginated/searchable/sortable
    the same way as TaskListAPI. Kept as a dedicated endpoint (rather than an active= filter
    on TaskListAPI) so callers don't need a client-side re-filter step."""
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Retrieve active Task List.",
        parameters=[
            OpenApiParameter(
                "task_source",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                required=False,
                enum=["company", "ig_mentor", "campus_mentor", "ig_lead", "platform"],
                description="Filter tasks by creator type — same semantics as TaskListAPI.",
            ),
        ],
        responses={200: inline_serializer("TaskActiveListResponse", fields={
            "data": s.ListField(child=s.DictField()),
            "pagination": s.DictField(),
        })},
    )
    def get(self, request):
        task_queryset = _build_task_queryset(active_filter=True)
        task_queryset = _apply_task_source_filter(task_queryset, request.query_params.get("task_source"))

        paginated_queryset = CommonUtils.get_paginated_queryset(
            task_queryset,
            request,
            search_fields=TASK_SEARCH_FIELDS,
            sort_fields=TASK_SORT_FIELDS,
        )

        task_serializer_data = TaskListSerializer(
            _with_gainer_counts(paginated_queryset.get("queryset")), many=True
        ).data

        return CustomResponse().paginated_response(
            data=task_serializer_data,
            pagination=paginated_queryset.get("pagination"),
        )


class TaskInactiveListAPI(APIView):
    """GET /dashboard/task/inactive/ — tasks with active=False. See TaskActiveListAPI."""
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Retrieve inactive Task List.",
        parameters=[
            OpenApiParameter(
                "task_source",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                required=False,
                enum=["company", "ig_mentor", "campus_mentor", "ig_lead", "platform"],
                description="Filter tasks by creator type — same semantics as TaskListAPI.",
            ),
        ],
        responses={200: inline_serializer("TaskInactiveListResponse", fields={
            "data": s.ListField(child=s.DictField()),
            "pagination": s.DictField(),
        })},
    )
    def get(self, request):
        task_queryset = _build_task_queryset(active_filter=False)
        task_queryset = _apply_task_source_filter(task_queryset, request.query_params.get("task_source"))

        paginated_queryset = CommonUtils.get_paginated_queryset(
            task_queryset,
            request,
            search_fields=TASK_SEARCH_FIELDS,
            sort_fields=TASK_SORT_FIELDS,
        )

        task_serializer_data = TaskListSerializer(
            _with_gainer_counts(paginated_queryset.get("queryset")), many=True
        ).data

        return CustomResponse().paginated_response(
            data=task_serializer_data,
            pagination=paginated_queryset.get("pagination"),
        )


class TaskListCSV(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Retrieve Task List C S V.",
        responses={200: OpenApiResponse(description="CSV file download of the task list")},
    )
    def get(self, request):
        task_queryset = _build_task_queryset(active_filter=True)

        task_queryset = CommonUtils.get_paginated_queryset(
            task_queryset,
            request,
            search_fields=TASK_SEARCH_FIELDS,
            sort_fields=TASK_SORT_FIELDS,
            is_pagination=False,
        )

        # Fail loudly instead of silently truncating: a CSV that quietly drops
        # rows past MAX_CSV_EXPORT_ROWS is worse than no cap at all — nothing in
        # the downloaded file itself would tell the caller data is missing.
        # Narrowing search/filter (or, longer-term, a proper off-request-path
        # bulk export) is on the caller, not a silent partial file.
        row_count = task_queryset.count()
        if row_count > MAX_CSV_EXPORT_ROWS:
            return CustomResponse(
                general_message=(
                    f"This export has {row_count} rows, over the {MAX_CSV_EXPORT_ROWS}-row "
                    "CSV limit. Narrow your search/filter, or contact the backend team "
                    "about a bulk export."
                )
            ).get_failure_response()

        task_serializer_data = TaskListSerializer(_with_gainer_counts(task_queryset), many=True).data

        return CommonUtils.generate_csv(task_serializer_data, "Task List")


class ImportTaskListCSV(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Create Import Task List C S V.",
        request=TaskImportSerializer,
        responses={200: TaskImportSerializer},
    )
    def post(self, request):
        file_obj = request.FILES.get("task_list", request.FILES.get("file"))
        if not file_obj:
            return CustomResponse(
                general_message="File not found."
            ).get_failure_response()

        excel_data = ImportCSV()
        excel_data = excel_data.read_excel_file(file_obj)

        if not excel_data:
            return CustomResponse(
                general_message="Empty csv file."
            ).get_failure_response()

        temp_headers = [
            "hashtag",
            "title",
            "description",
            "karma",
            "usage_count",
            "variable_karma",
            "level",
            "channel",
            "type",
            "ig",
            "org",
            "event",
        ]
        first_entry = excel_data[0]
        for key in temp_headers:
            if key not in first_entry:
                return CustomResponse(
                    general_message=f"{key} does not exist in the file."
                ).get_failure_response()

        excel_data = [row for row in excel_data if any(row.values())]

        if len(excel_data) - 1 > MAX_IMPORT_ROWS:
            return CustomResponse(
                general_message=f"File has too many rows (max {MAX_IMPORT_ROWS})."
            ).get_failure_response()

        valid_rows = []
        error_rows = []
        rows_to_validate = []

        hashtags_excel = set()
        # Bounded by upload size, not table size: only check the hashtags actually
        # present in this file, instead of pulling every hashtag in task_list.
        uploaded_hashtags = {row.get("hashtag") for row in excel_data[1:] if row.get("hashtag")}
        hashtags_db = set(
            TaskList.objects.filter(hashtag__in=uploaded_hashtags).values_list("hashtag", flat=True)
        )
        channels_to_fetch = set()
        task_types_to_fetch = set()
        levels_to_fetch = set()
        igs_to_fetch = set()
        orgs_to_fetch = set()

        for row in excel_data[1:]:
            hashtag = row.get("hashtag")
            if not hashtag:
                row["error"] = "Missing hashtag."
                error_rows.append(row)
                continue
            elif hashtag in hashtags_excel:
                row["error"] = f"Duplicate hashtag in excel: {hashtag}"
                error_rows.append(row)
                continue
            elif hashtag in hashtags_db:
                row["error"] = f"Duplicate hashtag in database: {hashtag}"
                error_rows.append(row)
                continue
            else:
                hashtags_excel.add(hashtag)

            title = row.get("title")
            if not title:
                row["error"] = "Missing title."
                error_rows.append(row)
                continue

            level = row.get("level")
            channel = row.get("channel")
            task_type = row.get("type")
            ig = row.get("ig")
            org = row.get("org")

            channels_to_fetch.add(channel)
            task_types_to_fetch.add(task_type)
            levels_to_fetch.add(level)
            igs_to_fetch.add(ig)
            orgs_to_fetch.add(org)
            rows_to_validate.append(row)

        channels = Channel.objects.filter(name__in=channels_to_fetch).values(
            "id", "name"
        )

        task_types = TaskType.objects.filter(title__in=task_types_to_fetch).values(
            "id", "title"
        )

        levels = Level.objects.filter(name__in=levels_to_fetch).values("id", "name")

        igs = InterestGroup.objects.filter(name__in=igs_to_fetch).values("id", "name")

        orgs = Organization.objects.filter(code__in=orgs_to_fetch).values("id", "code")

        channels_dict = {channel["name"]: channel["id"] for channel in channels}
        task_types_dict = {
            task_type["title"]: task_type["id"] for task_type in task_types
        }
        levels_dict = {level["name"]: level["id"] for level in levels}
        igs_dict = {ig["name"]: ig["id"] for ig in igs}
        orgs_dict = {org["code"]: org["id"] for org in orgs}
        events = Events.get_all_values()

        # bulk_create (below) inserts from raw ids and never runs
        # TaskImportSerializer.to_representation, which is what used to turn
        # channel_id/type_id/org_id/level_id/ig_id back into their display
        # name/title/code for the response. Capture those display values here,
        # while the original excel strings are still in scope, so success_data
        # can report the same values as before instead of raw ids.
        display_by_hashtag = {}

        for row in rows_to_validate:
            level = row.pop("level")
            channel = row.pop("channel")
            task_type = row.pop("type")
            ig = row.pop("ig")
            org = row.pop("org")

            task_type_id = task_types_dict.get(task_type)
            channel_id = channels_dict.get(channel) if channel is not None else None
            level_id = levels_dict.get(level) if level is not None else None
            ig_id = igs_dict.get(ig) if ig is not None else None
            org_id = orgs_dict.get(org) if org is not None else None
            event = row.get("event")

            if channel and not channel_id:
                row["error"] = f"Invalid channel: {channel}"
                error_rows.append(row)
            elif not task_type_id:
                row["error"] = f"Invalid task type: {task_type}"
                error_rows.append(row)
            elif level and not level_id:
                row["error"] = f"Invalid level: {level}"
                error_rows.append(row)
            elif ig and not ig_id:
                row["error"] = f"Invalid interest group: {ig}"
                error_rows.append(row)
            elif org and not org_id:
                row["error"] = f"Invalid organization: {org}"
                error_rows.append(row)
            elif event is not None and event not in events:
                row["error"] = f"Invalid event: {event}"
                error_rows.append(row)
            else:
                user_id = JWTUtils.fetch_user_id(request)
                row["id"] = str(uuid.uuid4())
                row["updated_by_id"] = user_id
                row["updated_at"] = DateTimeUtils.get_current_utc_time()
                row["created_by_id"] = user_id
                row["created_at"] = DateTimeUtils.get_current_utc_time()
                row["active"] = True
                row["channel_id"] = channel_id or None
                row["type_id"] = task_type_id
                row["level_id"] = level_id or None
                row["ig_id"] = ig_id or None
                row["org_id"] = org_id or None

                # Same display values TaskImportSerializer.to_representation used
                # to substitute in (name/title/code, not the id) — captured here
                # since bulk_create below won't run that representation step.
                display_by_hashtag[row["hashtag"]] = {
                    "level": level,
                    "channel": channel,
                    "type": task_type,
                    "ig": ig,
                    "org": org,
                }

                valid_fields = [
                    "id", "hashtag", "discord_link", "title", "description",
                    "karma", "channel_id", "type_id", "org_id", "event", "level_id", "ig_id",
                    "active", "variable_karma", "usage_count", "created_by_id",
                    "updated_by_id", "created_at", "updated_at"
                ]
                clean_row = {k: v for k, v in row.items() if k in valid_fields}
                valid_rows.append(clean_row)

        task_list_serializer = TaskImportSerializer(data=valid_rows, many=True)
        success_data = []
        if task_list_serializer.is_valid():
            # bulk_create instead of ListSerializer.save() (which would call
            # .create() once per row): one INSERT for the whole batch instead
            # of N individual ones. validated_data field names already map
            # 1:1 onto TaskList's constructor kwargs (verified against
            # TaskImportSerializer.Meta.fields above).
            with transaction.atomic():
                TaskList.objects.bulk_create([
                    TaskList(**row) for row in task_list_serializer.validated_data
                ])
            for task_data in task_list_serializer.validated_data:
                display = display_by_hashtag.get(task_data.get("hashtag"), {})
                success_data.append(
                    {
                        "hashtag": task_data.get("hashtag", ""),
                        "title": task_data.get("title", ""),
                        "description": task_data.get("description", ""),
                        "karma": task_data.get("karma", ""),
                        "usage_count": task_data.get("usage_count", ""),
                        "variable_karma": task_data.get("variable_karma", ""),
                        "level": display.get("level", ""),
                        "channel": display.get("channel", ""),
                        "type": display.get("type", ""),
                        "ig": display.get("ig", ""),
                        "org": display.get("org", ""),
                        "event": task_data.get("event", ""),
                    }
                )
        else:
            error_rows.append(task_list_serializer.errors)

        return CustomResponse(
            response={"Success": success_data, "Failed": error_rows}
        ).get_success_response()


_DROPDOWN_STATIC_ROLES = {
    RoleType.ADMIN.value,
    RoleType.FELLOW.value,
    RoleType.ASSOCIATE.value,
    RoleType.COMPANY.value,
    RoleType.MENTOR.value,
    RoleType.IG_LEAD.value,
}


def _require_task_dropdown_access(request):
    """Allow static task roles plus dynamic IG Leads (`{code} IGLead`) and Cluster Leads."""
    user_id = JWTUtils.fetch_user_id(request)
    jwt_roles = JWTUtils.fetch_role(request)
    if _DROPDOWN_STATIC_ROLES.intersection(jwt_roles):
        return None
    if has_any_ig_lead_role(user_id, jwt_roles):
        return None
    if get_user_cluster_lead_categories(user_id):
        return None
    return CustomResponse(
        general_message="You do not have the required role to access this page."
    ).get_unauthorized_response()


class ChannelDropdownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Channel Dropdown.",
        responses={200: inline_serializer("TaskChannelDropdownResponse", fields={
            "id": s.CharField(),
            "name": s.CharField(),
        })},
    )
    def get(self, request):
        if error := _require_task_dropdown_access(request):
            return error
        channels = _fetch_task_reference_data(keys=["channels"])["channels"]

        return CustomResponse(response=channels).get_success_response()


class IGDropdownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Task'], description="Retrieve I G Dropdown.",
        responses={200: inline_serializer("TaskIGDropdownResponse", fields={
            "id": s.CharField(),
            "name": s.CharField(),
        })},
    )
    def get(self, request):
        if error := _require_task_dropdown_access(request):
            return error
        igs = _fetch_task_reference_data(keys=["igs"])["igs"]
        return CustomResponse(response=igs).get_success_response()


class OrganizationDropdownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Organization Dropdown.",
        responses={200: inline_serializer("TaskOrganizationDropdownResponse", fields={
            "id": s.CharField(),
            "title": s.CharField(),
        })},
    )
    def get(self, request):
        if error := _require_task_dropdown_access(request):
            return error
        # Reference data is fetched with "code" too (for TaskBaseTemplateAPI/import,
        # which key organizations by code) — strip it here so this endpoint's
        # response shape (id, title) is unchanged.
        organizations = [
            {"id": org["id"], "title": org["title"]}
            for org in _fetch_task_reference_data(keys=["orgs"])["orgs"]
        ]
        return CustomResponse(response=organizations).get_success_response()


class LevelDropdownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Level Dropdown.",
        responses={200: inline_serializer("TaskLevelDropdownResponse", fields={
            "id": s.CharField(),
            "name": s.CharField(),
            "level_order": s.IntegerField(),
        })},
    )
    def get(self, request):
        if error := _require_task_dropdown_access(request):
            return error
        # level_order is the numeric rank used by downstream consumers (e.g. job
        # eligibility "Min/Max Level" rules, which compare against a user's
        # level_order). Returning it lets clients store the order rather than an
        # opaque id/name.
        levels = _fetch_task_reference_data(keys=["levels"])["levels"]
        return CustomResponse(response=levels).get_success_response()


class TaskTypesDropDownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Task Types Drop Down.",
        responses={200: TasktypeSerializer},
    )
    def get(self, request):
        if error := _require_task_dropdown_access(request):
            return error
        task_types = _fetch_task_reference_data(keys=["types"])["types"]
        return CustomResponse(response=task_types).get_success_response()


def _is_event_accessible(request, event_id):
    """
    Authorization check: is this event live (PUBLISHED/ONGOING) and within
    the caller's visibility scope? Lives in the view layer, not the
    serializer, since this is a permission decision, not a data-integrity
    one. Reuses the same predicate accessible_event_ids/linkable-events
    trust, so a task can never link to an event the caller can't see.
    """
    from api.dashboard.events.public_views import _get_viewer_id, _build_scope_filter
    from api.dashboard.events.serializers import get_live_events
    from db.events import Event

    viewer_id = _get_viewer_id(request)
    scope_filter = _build_scope_filter(viewer_id)

    return get_live_events().filter(
        scope_filter,
        status__in=[Event.Status.PUBLISHED, Event.Status.ONGOING],
        id=event_id,
    ).exists()


class EventDropDownApi(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Event Drop Down Api.",
        responses={200: inline_serializer("TaskEventDropdownResponse", fields={
            "events": s.ListField(child=s.CharField()),
        })},
    )
    def get(self, request):
        events = Events.get_all_values()
        return CustomResponse(response=events).get_success_response()


class TaskBaseTemplateAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.ASSOCIATE.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Task Base Template.",
        responses={200: OpenApiResponse(description="Excel template file download (task_base_template.xlsx)")},
    )
    def get(self, request):
        wb = load_workbook("./excel-templates/task_base_template.xlsx")
        ws = wb["Data Definitions"]
        ref_data = _fetch_task_reference_data()
        levels = [row["name"] for row in ref_data["levels"]]
        channels = [row["name"] for row in ref_data["channels"]]
        task_types = [row["title"] for row in ref_data["types"]]
        igs = [row["name"] for row in ref_data["igs"]]
        orgs = [row["code"] for row in ref_data["orgs"]]
        events = Events.get_all_values()

        data = {
            "level": levels,
            "channel": channels,
            "type": task_types,
            "ig": igs,
            "org": orgs,
            "event": events,
        }
        # Write data column-wise
        for col_num, (col_name, col_values) in enumerate(data.items(), start=1):
            for row, value in enumerate(col_values, start=2):
                ws.cell(row=row, column=col_num, value=value)
        # Save directly to an in-memory buffer — openpyxl accepts any file-like
        # object, so there's no need for the disk round trip a NamedTemporaryFile
        # requires.
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return FileResponse(
            buffer,
            as_attachment=True,
            filename="task_base_template.xlsx",
        )


class TaskTypeCrudAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(
        [
            RoleType.ADMIN.value,
            RoleType.COMPANY.value,
            RoleType.MENTOR.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Retrieve Task Type Crud.",
        responses={200: TasktypeSerializer},
    )
    def get(self, request):
        # select_related: TasktypeSerializer reads updated_by.full_name/created_by.full_name
        # per row (source="updated_by.full_name") — without this, each row triggers 2 extra
        # queries.
        taskType = TaskType.objects.select_related("updated_by", "created_by")
        paginated_queryset = CommonUtils.get_paginated_queryset(
            taskType,
            request,
            ["title"],
            {
                "title": "title",
                "updated_by": "updated_by",
                "created_by": "created_by",
                "updated_at": "updated_at",
                "created_at": "created_at",
            },
        )
        serializer = TasktypeSerializer(paginated_queryset.get("queryset"), many=True)

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Create Task Type Crud.",
        request=TaskTypeCreateUpdateSerializer,
        responses={200: TasktypeSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        serializer = TaskTypeCreateUpdateSerializer(
            data=request.data, context={"user_id": user_id}
        )
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(
                general_message="Task type added successfully"
            ).get_success_response()

        return CustomResponse(general_message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Task'], description="Delete Task Type Crud.",
        responses={200: TasktypeSerializer},
    )
    def delete(self, request, task_type_id):
        taskType = TaskType.objects.filter(id=task_type_id).first()
        if taskType is None:
            return CustomResponse(
                general_message="task type doesnt exist"
            ).get_failure_response()
        taskType.delete()
        return CustomResponse(
            general_message=f"{taskType.title} Deleted Successfully"
        ).get_success_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Task'],
        description="Update Task Type Crud.",
        responses={200: TaskTypeCreateUpdateSerializer},
    )
    def put(self, request, task_type_id):
        taskType = TaskType.objects.filter(id=task_type_id).first()
        if taskType is None:
            return CustomResponse(
                general_message="task type not found"
            ).get_failure_response()
        serializer = TaskTypeCreateUpdateSerializer(
            taskType, data=request.data, context={"request": request}
        )
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(
                general_message=f"{taskType.title} updated successfully"
            ).get_success_response()
        return CustomResponse(response=serializer.errors).get_failure_response()


# ---------------------------------------------------------------------------
# Admin & Cluster IG Lead: Task Approval Workflow
# ---------------------------------------------------------------------------

_MYSQL_INT32_MAX = 2147483647


def _parse_strict_int(val, field_name: str, minimum: int):
    """Parse an integer (or base-10 integer string), rejecting booleans, floats, and out-of-range ints."""
    if isinstance(val, bool) or isinstance(val, float):
        return None, f"{field_name} must be an integer >= {minimum}."
    if isinstance(val, str):
        stripped = val.strip()
        digits = stripped[1:] if stripped[:1] in "+-" else stripped
        if not stripped or not digits.isdigit():
            return None, f"{field_name} must be an integer >= {minimum}."
        try:
            parsed = int(stripped)
        except ValueError:
            return None, f"{field_name} must be an integer >= {minimum}."
    elif isinstance(val, int):
        parsed = val
    else:
        return None, f"{field_name} must be an integer >= {minimum}."
    if parsed < minimum or parsed > _MYSQL_INT32_MAX:
        return None, f"{field_name} must be between {minimum} and {_MYSQL_INT32_MAX}."
    return parsed, None


def _parse_admin_approval_overrides(data):
    """Validate optional Admin-only configuration fields passed during approval."""
    overrides = {}
    if "usage_count" in data:
        parsed, err = _parse_strict_int(data.get("usage_count"), "usage_count", 1)
        if err:
            return None, err
        overrides["usage_count"] = parsed

    if "variable_karma" in data:
        val = data.get("variable_karma")
        if isinstance(val, bool):
            overrides["variable_karma"] = val
        elif isinstance(val, str) and val.strip().lower() in ("true", "false"):
            overrides["variable_karma"] = val.strip().lower() == "true"
        else:
            return None, "variable_karma must be a boolean."

    if "bonus_karma" in data:
        val = data.get("bonus_karma")
        if val is None:
            overrides["bonus_karma"] = 0
        else:
            parsed, err = _parse_strict_int(val, "bonus_karma", 0)
            if err:
                return None, err
            overrides["bonus_karma"] = parsed

    if "bonus_time" in data:
        val = data.get("bonus_time")
        if val is None or val == "":
            overrides["bonus_time"] = None
        else:
            try:
                parsed_dt = parse_datetime(str(val))
            except ValueError:
                parsed_dt = None
            if parsed_dt is None:
                return None, "bonus_time must be a valid ISO-8601 datetime."
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=dt_timezone.utc)
            overrides["bonus_time"] = parsed_dt

    return overrides, None


class AdminTaskApprovalAPI(APIView):
    """
    GET   /api/v1/dashboard/task/pending/          — list tasks awaiting review (Admin or Cluster IG Lead)
    PATCH /api/v1/dashboard/task/<task_id>/review/ — approve, reject, or request changes on a pending task
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Task'], description="Retrieve Admin / Cluster IG Lead Task Approval Queue.",
        parameters=[
            OpenApiParameter("approval_status", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("source", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("ig_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("cluster", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("level_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("type_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("requested_by", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
        ],
        responses={200: inline_serializer("TaskAdminApprovalListResponse", fields={
            "tasks": s.ListField(child=s.DictField()),
            "pagination": s.DictField(),
        })},
    )
    def get(self, request):
        """List non-deleted tasks for Admin or matching Cluster IG Lead."""
        user_id = JWTUtils.fetch_user_id(request)
        jwt_roles = JWTUtils.fetch_role(request)
        admin_access = is_admin_user(user_id, jwt_roles)
        cluster_categories = get_user_cluster_lead_categories(user_id)
        if not (admin_access or cluster_categories):
            return CustomResponse(
                general_message="You do not have permission to review this task."
            ).get_unauthorized_response()

        if not admin_access and not cluster_categories:
            return CustomResponse(
                general_message="You do not have the required role to access this page."
            ).get_unauthorized_response()
        queryset = (
            TaskList.objects
            .select_related(
                "ig",
                "type",
                "level",
                "requested_by",
                "requested_by__company_profile",
                "reviewed_by_admin",
                "created_by",
                "updated_by",
            )
            .filter(is_deleted=False)
            .order_by("created_at")
        )

        if not admin_access:
            cluster_q = Q()
            for category in cluster_categories:
                cluster_q |= Q(ig__category__iexact=category)
            queryset = (
                queryset.filter(ig__isnull=False)
                .filter(cluster_q)
                .filter(ig_lead_task_filter_q())
            )

        approval_status = request.query_params.get("approval_status", "pending")
        if approval_status:
            queryset = queryset.filter(approval_status=approval_status)

        ig_lead_log_exists = ig_lead_submission_exists()

        # "source" is what this app sends today; "role" is kept as an alias for
        # any other existing caller.
        source = request.query_params.get("source") or request.query_params.get("role")

        if source == "mentor":
            queryset = queryset.filter(
                requested_by__isnull=False,
                requested_by__user_role_link_user__role__title=RoleType.MENTOR.value,
            ).exclude(ig_lead_log_exists)
        elif source == "company":
            queryset = queryset.filter(
                requested_by__isnull=False,
                requested_by__user_role_link_user__role__title=RoleType.COMPANY.value,
            ).exclude(ig_lead_log_exists)
        elif source == "ig_lead":
            queryset = queryset.filter(ig_lead_task_filter_q())
        elif source == "admin":
            queryset = queryset.filter(requested_by__isnull=True)

        if ig_id := request.query_params.get("ig_id"):
            queryset = queryset.filter(ig_id=ig_id)
        if cluster := request.query_params.get("cluster"):
            queryset = queryset.filter(ig__category__iexact=cluster.strip())
        if level_id := request.query_params.get("level_id"):
            queryset = queryset.filter(level_id=level_id)
        if type_id := request.query_params.get("type_id"):
            queryset = queryset.filter(type_id=type_id)
        if requested_by_id := request.query_params.get("requested_by"):
            queryset = queryset.filter(requested_by_id=requested_by_id)

        if admin_access:
            company_name = request.query_params.get("company_name")
            if company_name:
                queryset = queryset.filter(requested_by__company_profile__name__icontains=company_name)

            mentor_name = request.query_params.get("mentor_name")
            if mentor_name:
                queryset = queryset.filter(
                    requested_by__full_name__icontains=mentor_name,
                    requested_by__user_role_link_user__role__title=RoleType.MENTOR.value,
                ).distinct()

        # The role-title filters above join through a reverse FK
        # (requested_by__user_role_link_user__role__title); a user with more than
        # one matching UserRoleLink row would otherwise fan out into duplicate
        # TaskList rows here.
        queryset = queryset.distinct()

        paginated = CommonUtils.get_paginated_queryset(
            queryset,
            request,
            search_fields=[
                "title",
                "hashtag",
                "requested_by__company_profile__name",
                "requested_by__full_name",
                "ig__name",
            ],
            sort_fields={
                "createdAt": "created_at",
                "title": "title",
                "requestedAt": "requested_at",
            },
            is_pagination=True,
        )

        data = TaskAdminApprovalSerializer(paginated["queryset"], many=True).data

        return CustomResponse(
            general_message="Tasks fetched successfully.",
            response={"tasks": data, "pagination": paginated["pagination"]},
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Task'], description="Review and verify a pending task (Admin or matching Cluster IG Lead).",
        responses={200: inline_serializer("TaskAdminApprovalActionResponse", fields={
            "task_id": s.CharField(),
            "approval_status": s.CharField(),
            "active": s.BooleanField(),
            "rejection_reason": s.CharField(allow_null=True),
            "reviewed_by": s.CharField(allow_null=True),
            "reviewed_at": s.CharField(allow_null=True),
            "created_by": s.CharField(allow_null=True),
            "created_at": s.CharField(),
            "updated_by": s.CharField(allow_null=True),
            "updated_at": s.CharField(),
        })},
    )
    def patch(self, request, task_id):
        """
        Approve, reject, or request changes on a pending task.
        Body: { "action": "approve" | "reject" | "request_changes", "reason": "<required for reject/request_changes>" }
        """
        from django.utils import timezone as tz

        user_id = JWTUtils.fetch_user_id(request)
        jwt_roles = JWTUtils.fetch_role(request)
        admin_access = is_admin_user(user_id, jwt_roles)
        cluster_categories = get_user_cluster_lead_categories(user_id)
        if not (admin_access or cluster_categories):
            return CustomResponse(
                general_message="You do not have permission to review this task."
            ).get_unauthorized_response()

        action = request.data.get("action")
        if action not in ("approve", "reject", "request_changes"):
            return CustomResponse(
                general_message="Invalid action. Must be 'approve', 'reject', or 'request_changes'.",
                message={"error_code": "INVALID_ACTION"},
            ).get_failure_response()

        admin_only_keys = {"usage_count", "variable_karma", "bonus_karma", "bonus_time"}
        supplied_admin_keys = admin_only_keys.intersection(set(request.data.keys()))
        if supplied_admin_keys and not admin_access:
            return CustomResponse(
                general_message="Only Admins can set usage_count, variable_karma, bonus_karma, or bonus_time."
            ).get_unauthorized_response()

        overrides = {}
        if supplied_admin_keys:
            if action != "approve":
                return CustomResponse(
                    general_message="Task configuration overrides can only be applied when approving."
                ).get_failure_response()
            overrides, override_error = _parse_admin_approval_overrides(request.data)
            if override_error:
                return CustomResponse(general_message=override_error).get_failure_response()

        reason = ""
        if action in ("reject", "request_changes"):
            raw_reason = request.data.get("reason")
            if raw_reason is None or not isinstance(raw_reason, str) or not raw_reason.strip():
                err_msg = (
                    "A rejection reason is required."
                    if action == "reject"
                    else "A reason describing the requested changes is required."
                )
                return CustomResponse(
                    general_message=err_msg,
                    message={"error_code": "REASON_REQUIRED"},
                ).get_failure_response()
            reason = raw_reason.strip()

        expected_updated_at = request.data.get("expected_updated_at")
        expected_dt = None
        if expected_updated_at is not None and expected_updated_at != "":
            if not isinstance(expected_updated_at, str):
                return CustomResponse(
                    general_message="expected_updated_at must be a valid ISO-8601 datetime."
                ).get_failure_response()
            try:
                expected_dt = parse_datetime(expected_updated_at.strip())
            except ValueError:
                expected_dt = None
            if expected_dt is None:
                return CustomResponse(
                    general_message="expected_updated_at must be a valid ISO-8601 datetime."
                ).get_failure_response()
            try:
                if expected_dt.tzinfo is None:
                    expected_dt = expected_dt.replace(tzinfo=dt_timezone.utc)
                else:
                    expected_dt = expected_dt.astimezone(dt_timezone.utc)
            except OverflowError:
                return CustomResponse(
                    general_message="expected_updated_at must be a valid ISO-8601 datetime."
                ).get_failure_response()
        reviewer_user = User.every.filter(id=user_id).first()
        now = tz.now()

        # select_for_update + atomic: prevent concurrent edits/deletes/reviews
        # from bypassing authorization, status, or revision checks.
        with transaction.atomic():
            task = (
                TaskList.objects
                .select_for_update()
                .select_related("ig", "requested_by", "created_by", "updated_by")
                .filter(id=task_id, is_deleted=False)
                .first()
            )
            if not task:
                return CustomResponse(
                    general_message="Task not found.",
                    message={"error_code": "TASK_NOT_FOUND"},
                ).get_failure_response()

            ig_category = (task.ig.category or "").strip().lower() if task.ig else None
            cluster_access = bool(
                ig_category
                and ig_category in cluster_categories
                and is_ig_lead_submitted_task(task)
            )
            if not (admin_access or cluster_access):
                return CustomResponse(
                    general_message="You do not have permission to review this task."
                ).get_unauthorized_response()

            if (task.requested_by_id and str(task.requested_by_id) == str(user_id)) or (
                task.created_by_id and str(task.created_by_id) == str(user_id)
            ):
                return CustomResponse(
                    general_message="You cannot review your own submitted task."
                ).get_unauthorized_response()

            if task.approval_status != "pending":
                return CustomResponse(
                    general_message=f"Only pending tasks can be reviewed. Current status: '{task.approval_status}'.",
                    message={"error_code": "INVALID_STATUS_TRANSITION"},
                ).get_failure_response()

            if expected_dt is not None:
                task_updated_utc = (
                    task.updated_at.replace(tzinfo=dt_timezone.utc)
                    if task.updated_at.tzinfo is None
                    else task.updated_at.astimezone(dt_timezone.utc)
                )
                if expected_dt != task_updated_utc:
                    return CustomResponse(
                        general_message="Task was modified after it was loaded for review. Please refresh and try again.",
                        message={"error_code": "TASK_MODIFIED"},
                    ).get_failure_response(status_code=409, http_status_code=status.HTTP_409_CONFLICT)

            old_data = build_task_snapshot(task)

            if action == "approve":
                task.approval_status = "approved"
                task.active = True
                task.rejection_reason = None
                for field, value in overrides.items():
                    setattr(task, field, value)
                message = "Task approved and is now live."
                notif_title = "Task Approved"
                notif_desc = f'Your task "{task.title}" has been approved and is now live.'
                remarks = "Task approved and activated"
            elif action == "reject":
                task.approval_status = "rejected"
                task.active = False
                task.rejection_reason = reason
                message = "Task rejected."
                notif_title = "Task Rejected"
                notif_desc = f'Your task "{task.title}" was rejected: {reason}'
                remarks = reason
            else:
                task.approval_status = "changes_requested"
                task.active = False
                task.rejection_reason = reason
                message = "Changes requested."
                notif_title = "Task Changes Requested"
                notif_desc = f'Changes requested for "{task.title}": {reason}'
                remarks = reason

            task.reviewed_by_admin = reviewer_user
            task.reviewed_at = now
            task.updated_by = reviewer_user

            update_fields = [
                "approval_status",
                "active",
                "rejection_reason",
                "reviewed_by_admin",
                "reviewed_at",
                "updated_by",
                "updated_at",
            ] + list(overrides.keys())
            task.save(update_fields=update_fields)

            if reviewer_user:
                log_task_action(
                    action_type=SystemActionLog.ActionType.TASK_REVIEW.value,
                    task=task,
                    actor_user=reviewer_user,
                    subject_user=task.requested_by,
                    old_data=old_data,
                    new_data=build_task_snapshot(task),
                    remarks=remarks,
                )

        if reviewer_user:
            notify_task_submitter(
                task=task,
                actor_user=reviewer_user,
                title=notif_title,
                description=notif_desc,
                button="View",
                url=f"/dashboard/ig/tasks/{task.id}/" if is_ig_lead_submitted_task(task) else None,
            )

        return CustomResponse(
            general_message=message,
            response={
                "task_id":          str(task.id),
                "approval_status":  task.approval_status,
                "active":           task.active,
                "rejection_reason": task.rejection_reason,
                "reviewed_by":      str(reviewer_user.id) if reviewer_user else None,
                "reviewed_at":      task.reviewed_at.isoformat() if task.reviewed_at else None,
                "created_by":       task.created_by.full_name if task.created_by else None,
                "created_at":       task.created_at.isoformat(),
                "updated_by":       reviewer_user.full_name if reviewer_user else None,
                "updated_at":       task.updated_at.isoformat(),
            },
        ).get_success_response()
