from rest_framework.views import APIView
from django.db import transaction
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiResponse

from utils.intern_permissions import by_current_members, include_former, is_admin, scope_records
from utils.intern_task_complexity import questionnaire
from utils.intern_task_karma import task_days_late
from utils.intern_task_state import is_submitted
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.types import (
    InternLateReasonStatus, InternTaskAppraisalStatus, InternTaskRating, InternTaskStatus, RoleType,
)
from utils.utils import CommonUtils, DateTimeUtils
from db.intern import InternTask, InternTaskAppraisal
from api.dashboard.intern.tasks.karma_fields import task_context
from .serializers import REVIEW_FIELDS, ManageInternTaskSerializer

NOTE_MAX_LENGTH = 1000

# Plain interns use intern/tasks/ for their own tasks.
TASK_MANAGE_ROLES = [RoleType.ADMIN.value, RoleType.INTERN_LEAD.value]


def scoped_tasks(request):
    """Tasks the caller may manage: Admin all; Lead those assigned in their team (former members included)."""
    return scope_records(InternTask.objects.select_related('assigned_to', 'team', 'verified_by'), request)


def _bad(message):
    return CustomResponse(general_message=message).get_failure_response()


def read_note(data, field, required=None, max_length=NOTE_MAX_LENGTH):
    """
    (text or None, None) for an optional text field of a request body, or (None, error).
    `required` is the error to give when it is empty.
    """
    note = data.get(field)
    if note is not None and not isinstance(note, str):
        return None, f"{field} must be text."
    note = (note or '').strip()
    if len(note) > max_length:
        return None, f"{field} can be at most {max_length} characters."
    if required and not note:
        return None, required
    return note or None, None


def own_task_error(task, user_id):
    """Nobody reviews their own task, Admins included."""
    if str(task.assigned_to_id) == str(user_id):
        return "You can't review your own task."
    return None


class ManageInternTaskAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "List intern tasks, or one task by id. Admin: every team (optional `team_id`). Intern "
            "Lead: tasks assigned in their team. The list shows by default only tasks of people "
            "who are still current members of that team (INACTIVE included); `include_former=true` "
            "also returns those of people who have left, and, for Admins, tasks from before teams. "
            "One task by id includes former members."
        ),
        parameters=[
            OpenApiParameter(name='team_id', description='Admin only: one team', required=False, type=str),
            OpenApiParameter(name='include_former', description='true: also people who left the team', required=False, type=str),
        ],
        responses={200: ManageInternTaskSerializer(many=True)},
    )
    def get(self, request, task_id=None):
        if task_id:
            task = scoped_tasks(request).filter(id=task_id).first()
            if not task:
                return CustomResponse(general_message="Task not found.").get_failure_response()
            serializer = ManageInternTaskSerializer(task)
            return CustomResponse(response=serializer.data).get_success_response()

        tasks = scoped_tasks(request).order_by('-created_at')
        if not include_former(request):
            tasks = by_current_members(tasks, user_field='assigned_to_id')
        team_id = request.query_params.get('team_id')
        if team_id and is_admin(request):
            tasks = tasks.filter(team_id=team_id)
        
        paginated_queryset = CommonUtils.get_paginated_queryset(
            tasks, request,
            ['title', 'status', 'category', 'assigned_to__full_name'],
            {'created_at': 'created_at', 'status': 'status'}
        )
        
        page = list(paginated_queryset.get("queryset"))
        serializer = ManageInternTaskSerializer(page, many=True, context=task_context(page))
        return CustomResponse(
            response={
                "data": serializer.data,
                "pagination": paginated_queryset.get("pagination")
            }
        ).get_success_response()

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Create an intern task. `acceptance_criteria` and `complexity_answers` (see "
            "tasks/questionnaire/) are required. The complexity is suggested from the answers; "
            "`complexity` may move it one level with `complexity_override_reason`. "
            "The assignee must be a current member who isn't INACTIVE; an "
            "Intern Lead can only assign to members of their own team. The task belongs to the "
            "assignee's current team."
        ),
        responses={200: OpenApiResponse(description="Task created successfully.")},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        serializer = ManageInternTaskSerializer(
            data=request.data, context={'user_id': user_id, 'request': request}
        )
        
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(general_message="Task created successfully.").get_success_response()
            
        return CustomResponse(response=serializer.errors).get_failure_response()

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Update an intern task (partial update). Admin: any task. Intern Lead: tasks assigned "
            "in their team, including those of people who have since left. Changing assigned_to "
            "checks the new assignee like a create, and moves the task to their current team. After "
            "the first submission the deadline, complexity and acceptance criteria are locked, and a "
            "submitted task goes back to the intern only through send-back/."
        ),
        responses={200: OpenApiResponse(description="Task updated successfully.")},
    )
    def patch(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)

        # Scope and validate the same locked task that the serializer will save.
        with transaction.atomic():
            task = scoped_tasks(request).select_for_update(of=('self',)).filter(id=task_id).first()
            if not task:
                return CustomResponse(general_message="Task not found.").get_failure_response()

            request_data = request.data

            old_data = {
                "title": task.title,
                "description": task.description,
                "category": task.category,
                "hashtag": task.hashtag,
                "complexity": task.complexity,
                "assigned_to_id": task.assigned_to_id,
                "status": task.status,
                "deadline": task.deadline.isoformat() if task.deadline else None,
                "acceptance_criteria": task.acceptance_criteria,
                "complexity_answers": task.complexity_answers,
                "complexity_override_reason": task.complexity_override_reason,
                "remark": task.remark,
            }

            serializer = ManageInternTaskSerializer(
                task, data=request_data, partial=True, context={'user_id': user_id, 'request': request}
            )

            if serializer.is_valid():
                serializer.save()

                from db.mentor import SystemActionLog
                new_data ={k: v for k, v in request_data.items() if k in old_data}

                if new_data:
                    SystemActionLog.objects.create(
                        action_type=SystemActionLog.ActionType.INTERN_TASK_UPDATE.value,
                        actor_user_id=user_id,
                        subject_user_id=task.assigned_to_id,
                        entity_name='intern_task',
                        entity_id=task.id,
                        old_data=old_data,
                        new_data=new_data
                    )

                return CustomResponse(general_message="Task updated successfully.").get_success_response()

            return CustomResponse(response=serializer.errors).get_failure_response()

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description="Delete an intern task. Same scope as update; a verified task can't be deleted.",
        responses={200: OpenApiResponse(description="Task deleted successfully.")},
    )
    def delete(self, request, task_id):
        with transaction.atomic():
            task = scoped_tasks(request).select_for_update(of=('self',)).filter(id=task_id).first()
            if not task:
                return CustomResponse(general_message="Task not found.").get_failure_response()

            if task.is_verified:
                return CustomResponse(general_message="Cannot delete a verified task. Revoke verification first.").get_failure_response()
            if InternTaskAppraisal.objects.filter(task_id=task.id).exists():
                return _bad("Cannot delete a task that has been appraised.")

            task.delete()
        return CustomResponse(general_message="Task deleted successfully.").get_success_response()

class ManageInternTasksByInternAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Tasks assigned to one intern (by muid). Admin: all their tasks. Intern Lead: only "
            "their tasks assigned in the Lead's team."
        ),
        responses={200: ManageInternTaskSerializer(many=True)},
    )
    def get(self, request, muid):
        from db.user import User
        user = User.objects.filter(muid=muid).first()
        if not user:
            return CustomResponse(general_message=f"User with muid '{muid}' not found.").get_failure_response()

        tasks = scoped_tasks(request).filter(assigned_to_id=user.id).order_by('-created_at')

        paginated_queryset = CommonUtils.get_paginated_queryset(
            tasks, request,
            ['title', 'status', 'category'],
            {'created_at': 'created_at', 'status': 'status', 'deadline': 'deadline'}
        )

        page = list(paginated_queryset.get("queryset"))
        serializer = ManageInternTaskSerializer(page, many=True, context=task_context(page))
        return CustomResponse(
            response={
                "data": serializer.data,
                "pagination": paginated_queryset.get("pagination")
            }
        ).get_success_response()

def _log_review(action, user_id, task, old_data, new_data):
    from db.mentor import SystemActionLog
    SystemActionLog.objects.create(
        action_type=SystemActionLog.ActionType[action].value,
        actor_user_id=user_id,
        subject_user_id=task.assigned_to_id,
        entity_name='intern_task',
        entity_id=task.id,
        old_data=old_data,
        new_data=new_data,
    )


class InternTaskQuestionnaireAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([*TASK_MANAGE_ROLES, RoleType.APPRAISER.value])
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "The complexity questionnaire: questions with their options and points, the score bands, "
            "and the limits set by the duration answer. Use it to show the suggestion live; the "
            "server scores the answers again when the task is saved."
        ),
        responses={200: OpenApiResponse(description="Questionnaire.")},
    )
    def get(self, request):
        return CustomResponse(response=questionnaire()).get_success_response()


class ManageInternTaskVerifyAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Verify a submitted intern task and pass it to the Appraisers. No karma is given here: it "
            "is calculated and credited when an Appraiser approves the task. Body: "
            "`late_reason_status` (ACCEPTED or NOT_ACCEPTED, required when the task is late and the "
            "intern gave a reason), `suggested_rating` (NEEDS_IMPROVEMENT, GOOD or EXCELLENT) and "
            "`comment` for the Appraiser, both optional. Admin: any task. Intern Lead: tasks assigned "
            "in their team (including people who have since left). Nobody can verify their own task."
        ),
        responses={200: OpenApiResponse(description="Task verified and waiting for appraisal.")},
    )
    def post(self, request, task_id):
        admin_id = JWTUtils.fetch_user_id(request)

        # Older clients still send karma_awarded; only "no karma" is accepted.
        if request.data.get('karma_awarded') not in (None, '', 0, '0'):
            return _bad("Karma is calculated when the task is appraised. It can't be set here.")
        rating = request.data.get('suggested_rating') or None
        if rating is not None and rating not in InternTaskRating.get_all_values():
            return _bad(f"suggested_rating must be one of {', '.join(InternTaskRating.get_all_values())}.")
        decision = request.data.get('late_reason_status') or None
        if decision is not None and decision not in InternLateReasonStatus.get_all_values():
            return _bad("late_reason_status must be ACCEPTED or NOT_ACCEPTED.")
        comment, error = read_note(request.data, 'comment')
        if error:
            return _bad(error)

        with transaction.atomic():
            # Load and lock the task once, and run every check on that locked
            # row: two verify requests at the same time can't both pass, and a
            # reassignment can't slip in between the checks and the change.
            task = scoped_tasks(request).select_for_update(of=('self',)).filter(id=task_id).first()
            if not task:
                return _bad("Task not found.")
            own = own_task_error(task, admin_id)
            if own:
                return _bad(own)
            if task.is_verified:
                return _bad("Task is already verified.")
            if not is_submitted(task):
                return _bad("The intern hasn't submitted this task yet.")

            if not task.submitted_at:
                # Verified and then revoked in the old flow, which didn't record it.
                task.submitted_at = DateTimeUtils.get_current_utc_time()
            late = task_days_late(task) > 0
            if not late:
                decision = None
            elif task.late_reason:
                if decision is None:
                    return _bad("This task is late. Mark the reason for the delay as accepted or not accepted.")
            elif decision == InternLateReasonStatus.ACCEPTED.value and task.questionnaire_version:
                return _bad("The intern gave no reason for the delay, so there is nothing to accept.")
            elif decision is None:
                # Older tasks had no field for a reason; the Lead may still accept those.
                decision = InternLateReasonStatus.NOT_ACCEPTED.value

            old_status = task.status
            task.is_verified = True
            task.verified_by_id = admin_id
            # Handed in as "in review" or "completed", verified work is completed.
            task.status = InternTaskStatus.COMPLETED.value
            task.karma_awarded = 0
            task.late_reason_status = decision
            task.lead_suggested_rating = rating
            task.lead_comment = comment
            task.appraisal_status = InternTaskAppraisalStatus.PENDING.value
            task.appraisal_note = None
            task.updated_by_id = admin_id
            task.save()

            _log_review(
                'INTERN_TASK_UPDATE', admin_id, task,
                {"is_verified": False, "status": old_status},
                {
                    "is_verified": True, "status": task.status, "verified_by": admin_id,
                    "late_reason_status": decision, "suggested_rating": rating,
                },
            )

        return CustomResponse(
            general_message="Task verified. It is now waiting for appraisal."
        ).get_success_response()


class ManageInternTaskSendBackAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(TASK_MANAGE_ROLES)
    @extend_schema(
        tags=['Dashboard - Intern'],
        description=(
            "Send a submitted task back to the intern with a `note` (required), which they see as the "
            "task's remark. The task goes to IN_PROGRESS and keeps its first submission time. Same "
            "scope as verify."
        ),
        responses={200: OpenApiResponse(description="Task sent back to the intern.")},
    )
    def post(self, request, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        note, error = read_note(request.data, 'note', required="Write a note telling the intern what to fix.")
        if error:
            return _bad(error)

        with transaction.atomic():
            task = scoped_tasks(request).select_for_update(of=('self',)).filter(id=task_id).first()
            if not task:
                return _bad("Task not found.")
            own = own_task_error(task, user_id)
            if own:
                return _bad(own)
            if task.is_verified:
                return _bad("Task is already verified, so it can't be sent back.")
            if not is_submitted(task):
                return _bad("Only a submitted task can be sent back.")

            old_status = task.status
            task.status = InternTaskStatus.IN_PROGRESS.value
            task.remark = note
            for field in REVIEW_FIELDS:
                setattr(task, field, None)
            task.updated_by_id = user_id
            task.save()
            _log_review(
                'INTERN_TASK_UPDATE', user_id, task,
                {"status": old_status}, {"status": task.status, "remark": note},
            )

        return CustomResponse(general_message="Task sent back to the intern.").get_success_response()
