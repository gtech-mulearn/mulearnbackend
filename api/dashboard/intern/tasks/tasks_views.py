from django.db import transaction
from django.db.models import Q
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiResponse

from utils.intern_permissions import current_membership, working_membership_error
from utils.intern_task_state import TaskStateError, apply_intern_status
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.types import RoleType, InternTaskStatus
from utils.utils import CommonUtils
from db.intern import InternTask
from .karma_fields import task_context
from .serializers import InternTaskSerializer


class InternTaskDetailAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.INTERN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description="Retrieve one of the intern's own tasks, from any team they were in.",
        responses={200: InternTaskSerializer},
    )
    def get(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        task = InternTask.objects.select_related('team', 'assigned_to', 'created_by').filter(
            id=task_id, assigned_to_id=user_id
        ).first()
        if not task:
            return CustomResponse(general_message="Task not found.").get_failure_response()
        serializer = InternTaskSerializer(task)
        return CustomResponse(response=serializer.data).get_success_response()


class InternTaskSubmitAPI(APIView):
    """
    Allows an intern to directly set task status and output_link
    without going through a timesheet submission.
    """
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.INTERN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Directly submit a task update: set status and/or output_link. "
            "COMPLETED and WAITING_FOR_REVIEW submit the task: they need an http(s) output_link, "
            "and `late_reason` when it is past the deadline (approved leave days don't count). The "
            "first submission time is kept if the task is sent back and submitted again. After "
            "submitting, only the link and the late reason can change until the Lead verifies the "
            "task or sends it back. Works for the intern's own tasks "
            "from any team, so an unfinished task from an earlier team can still be submitted "
            "for that team's Lead to verify."
        ),
        responses={200: OpenApiResponse(description="Task submitted successfully.")},
    )
    def patch(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        error = working_membership_error(current_membership(user_id))
        if error:
            return CustomResponse(general_message=error).get_failure_response()
        status = request.data.get('status')
        output_link = request.data.get('output_link')
        late_reason = request.data.get('late_reason')

        if not status and output_link is None and late_reason is None:
            return CustomResponse(general_message="At least one of status or output_link is required.").get_failure_response()

        editable = InternTaskStatus.intern_editable()
        if status and status not in editable:
            return CustomResponse(general_message=f"Invalid status '{status}'. Valid values: {editable}").get_failure_response()

        with transaction.atomic():
            # Locked, so a submission can't overlap the Lead verifying, editing or
            # reassigning the same task.
            task = InternTask.objects.select_for_update().filter(id=task_id, assigned_to_id=user_id).first()
            if not task:
                return CustomResponse(general_message="Task not found.").get_failure_response()

            old_data = {'status': task.status, 'output_link': task.output_link}
            try:
                fields = apply_intern_status(task, status, output_link, late_reason)
            except TaskStateError as error:
                return CustomResponse(general_message=str(error)).get_failure_response()

            if fields:
                task.save(update_fields=[*fields, 'updated_at'])

                from db.mentor import SystemActionLog
                SystemActionLog.objects.create(
                    action_type=SystemActionLog.ActionType.INTERN_TASK_UPDATE.value,
                    actor_user_id=user_id,
                    subject_user_id=user_id,
                    entity_name='intern_task',
                    entity_id=task.id,
                    old_data=old_data,
                    new_data={'status': task.status, 'output_link': task.output_link}
                )

        return CustomResponse(general_message="Task status updated successfully.").get_success_response()

class InternTaskMineAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.INTERN.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "The intern's tasks. By default those of their current team (plus tasks from before "
            "teams); `all=true` also returns tasks from teams they were in before. Each task has "
            "`team`."
        ),
        parameters=[OpenApiParameter(name='all', description='true: tasks from every team', required=False, type=str)],
        responses={200: InternTaskSerializer(many=True)},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        tasks = (
            InternTask.objects.select_related('team', 'assigned_to', 'created_by')
            .filter(assigned_to_id=user_id).order_by('-created_at')
        )
        if request.query_params.get('all', '').lower() not in ('true', '1'):
            link = current_membership(user_id)
            current_team = Q(team_id=link.team_id) if link else Q(pk__in=[])
            tasks = tasks.filter(current_team | Q(team__isnull=True))

        paginated_queryset = CommonUtils.get_paginated_queryset(
            tasks, request,
            ['title', 'status'],
            {'created_at': 'created_at', 'status': 'status'}
        )

        page = list(paginated_queryset.get("queryset"))
        serializer = InternTaskSerializer(page, many=True, context=task_context(page))
        return CustomResponse(
            response={
                "data": serializer.data,
                "pagination": paginated_queryset.get("pagination")
            }
        ).get_success_response()
