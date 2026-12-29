from datetime import timedelta
import uuid, json
from collections import defaultdict
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect
from rest_framework.views import APIView
from api.notification.notifications_utils import NotificationUtils
from api.notification.broadcast_utils import BroadcastUtils
from api.dashboard.campus.campus_score import guards as campus_score_guards
from db.learning_circle import (
    CircleMeetAttendeeReport,
    CircleMeetAttendees,
    CircleMeetTasks,
    CircleMeetingLog,
    LearningCircle,
    UserCircleLink,
)
from db.task import KarmaActivityLog, TaskList, Wallet
from db.user import User
from utils.response import CustomResponse
from utils.types import Lc, RoleType
from utils.utils import DateTimeUtils, send_template_mail
from utils.permission import CustomizePermission, JWTUtils, role_required
from .dash_ig_helper import (
    get_today_start_end,
    get_week_start_end,
    is_learning_circle_member,
    is_valid_learning_circle,
)
from .dash_lc_serializer import (
    AddMemberSerializer,
    CircleAttendeeReportSerializer,
    CircleMeetBasicDetails,
    CircleMeetDetailSerializer,
    CircleMeetTasksSerializer,
    IgTaskDetailsSerializer,
    LearningCircleCreateSerializer,
    LearningCircleDetailsSerializer,
    LearningCircleJoinSerializer,
    LearningCircleMainSerializer,
    LearningCircleMemberListSerializer,
    LearningCircleNoteSerializer,
    LearningCircleSerializer,
    LearningCircleStatsSerializer,
    LearningCircleUpdateSerializer,
    MeetRecordsCreateEditDeleteSerializer,
    ScheduleMeetingSerializer,
    CircleMeetSerializer,
)
from decouple import config
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from rest_framework import serializers as s
from utils.schema_utils import CustomResponseSerializer

BE_DOMAIN = config("BE_DOMAIN_NAME")


class UserLearningCircleListApi(APIView):
    """
    API endpoint for listing a user's learning circles.

    Endpoint: /api/v1/dashboard/lc/ (GET)

    Returns:
        CustomResponse: A custom response containing a list of learning circles
        associated with the user.
    """

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve User Learning Circle List Api.",
        responses={200: inline_serializer("LcUserCircleListResponse", fields={
            "hasError": s.BooleanField(default=False),
            "statusCode": s.IntegerField(default=200),
            "message": s.DictField(),
            "response": inline_serializer("LcUserCircleItem", many=True, fields={
                "id": s.CharField(),
                "name": s.CharField(),
                "circle_code": s.CharField(),
                "ig": s.CharField(help_text="Interest group name"),
                "org": s.CharField(allow_null=True, help_text="Organisation title"),
                "meet_place": s.CharField(allow_null=True),
                "meet_time": s.CharField(allow_null=True),
                "updated_by": s.CharField(),
                "updated_at": s.DateTimeField(),
                "created_by": s.CharField(),
                "created_at": s.DateTimeField(),
                "member_count": s.IntegerField(),
            }),
        })},
    )
    def get(self, request):  # Lists user's learning circle
        user_id = JWTUtils.fetch_user_id(request)

        learning_queryset = LearningCircle.objects.filter(
            user_circle_link_circle__user_id=user_id,
            user_circle_link_circle__accepted=1,
        )

        learning_serializer = LearningCircleSerializer(learning_queryset, many=True)

        return CustomResponse(response=learning_serializer.data).get_success_response()


class LearningCircleMainApi(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Learning Circle Main Api.",
        responses={200: inline_serializer("LcMainListResponse", fields={
            "hasError": s.BooleanField(default=False),
            "statusCode": s.IntegerField(default=200),
            "message": s.DictField(),
            "response": inline_serializer("LcMainItem", many=True, fields={
                "id": s.CharField(),
                "name": s.CharField(),
                "ig_name": s.CharField(),
                "org_name": s.CharField(allow_null=True),
                "member_count": s.IntegerField(),
                "members": s.ListField(child=s.DictField(), allow_null=True),
                "meet_place": s.CharField(allow_null=True),
                "meet_time": s.CharField(allow_null=True),
                "lead_name": s.CharField(allow_null=True),
                "ismember": s.BooleanField(),
                "karma": s.IntegerField(),
            }),
        })},
    )
    def post(self, request):
        all_circles = LearningCircle.objects.all()
        if JWTUtils.is_logged_in(request):
            ig_id = request.data.get("ig_id")
            org_id = request.data.get("org_id")
            district_id = request.data.get("district_id")

            if district_id:
                all_circles = all_circles.filter(org__district_id=district_id)

            if org_id:
                all_circles = all_circles.filter(org_id=org_id)

            if ig_id:
                all_circles = all_circles.filter(ig_id=ig_id)

            if ig_id or org_id or district_id:
                serializer = LearningCircleMainSerializer(all_circles, many=True)
            else:
                random_circles = all_circles.exclude(
                    (Q(meet_time__isnull=True) | Q(meet_time=""))
                    & (Q(meet_place__isnull=True) | Q(meet_place=""))
                ).order_by("?")[:9]

                # random_circles = all_circles.order_by('?')[:9]

                serializer = LearningCircleMainSerializer(random_circles, many=True)
            sorted_data = sorted(
                serializer.data, key=lambda x: x.get("karma", 0), reverse=True
            )
            return CustomResponse(response=sorted_data).get_success_response()
        else:
            random_circles = all_circles.exclude(
                (Q(meet_time__isnull=True) | Q(meet_time=""))
                & (Q(meet_place__isnull=True) | Q(meet_place=""))
            ).order_by("?")[:9]

            serializer = LearningCircleMainSerializer(random_circles, many=True)
            # for ordered_dict in serializer.data:
            #     ordered_dict.pop('ismember', None)
            sorted_data = sorted(
                serializer.data, key=lambda x: x.get("karma", 0), reverse=True
            )
            return CustomResponse(response=sorted_data).get_success_response()


class LearningCircleStatsAPI(APIView):
    """
    API endpoint for retrieving basic data about all learning circles.

    Endpoint: /api/v1/dashboard/lc/data/ (GET)

    Returns:
        CustomResponse: A custom response containing data about all learning circles.
    """

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Learning Circle Stats.",
        responses={200: LearningCircleStatsSerializer},
    )
    def get(self, request):
        learning_circle = LearningCircle.objects.all()

        serializer = LearningCircleStatsSerializer(learning_circle, many=False)

        return CustomResponse(response=serializer.data).get_success_response()


class LearningCircleCreateApi(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Learning Circle Create Api.",
        request=LearningCircleCreateSerializer,
        responses={200: inline_serializer("LcCreateResponse", fields={
            "hasError": s.BooleanField(default=False),
            "statusCode": s.IntegerField(default=200),
            "message": s.DictField(),
            "response": inline_serializer("LcCreatePayload", fields={
                "circle_id": s.CharField(),
            }),
        })},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        serializer = LearningCircleCreateSerializer(
            data=request.data, context={"user_id": user_id}
        )
        if serializer.is_valid():
            circle = serializer.save()

            # Broadcast new LC creation to all campus members (if the circle belongs to a campus)
            creator = User.objects.filter(id=user_id).first()
            if creator and circle.org_id:
                BroadcastUtils.create_broadcast(
                    title='New Learning Circle Created',
                    description=f'A new Learning Circle "{circle.title}" has been formed in your campus!',
                    target_type='campus',
                    target_id=circle.org_id,
                    created_by=creator,
                    expiry_key='lc_created',
                    url=f'/dashboard/learning-circle/',
                )

            return CustomResponse(
                general_message="LearningCircle created successfully",
                response={"circle_id": circle.id},
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()


class LearningCircleListMembersApi(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Learning Circle List Members Api.",
        responses={200: inline_serializer("LcMemberListResponse", fields={
            "hasError": s.BooleanField(default=False),
            "statusCode": s.IntegerField(default=200),
            "message": s.DictField(),
            "response": inline_serializer("LcMemberItem", many=True, fields={
                "full_name": s.CharField(),
                "discord_id": s.CharField(allow_null=True),
                "level": s.CharField(allow_null=True),
                "lc_karma": s.IntegerField(),
            }),
        })},
    )
    def get(self, request, circle_id):
        # learning_circle = LearningCircle.objects.filter(
        #     id=circle_id
        # )
        user_learning_circle = UserCircleLink.objects.filter(circle_id=circle_id)

        if not user_learning_circle.exists():
            return CustomResponse(
                general_message="Learning Circle Not Exists"
            ).get_failure_response()

        serializer = LearningCircleMemberListSerializer(
            user_learning_circle, many=True, context={"circle_id": circle_id}
        )

        return CustomResponse(response=serializer.data).get_success_response()


class TotalLearningCircleListApi(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Total Learning Circle List Api.",
        responses={200: inline_serializer("LcTotalListResponse", fields={
            "hasError": s.BooleanField(default=False),
            "statusCode": s.IntegerField(default=200),
            "message": s.DictField(),
            "response": inline_serializer("LcTotalListItem", many=True, fields={
                "id": s.CharField(),
                "name": s.CharField(),
                "circle_code": s.CharField(),
                "ig": s.CharField(help_text="Interest group name"),
                "org": s.CharField(allow_null=True, help_text="Organisation title"),
                "meet_place": s.CharField(allow_null=True),
                "meet_time": s.CharField(allow_null=True),
                "updated_by": s.CharField(),
                "updated_at": s.DateTimeField(),
                "created_by": s.CharField(),
                "created_at": s.DateTimeField(),
                "member_count": s.IntegerField(),
            }),
        })},
    )
    def post(self, request, circle_code=None):
        user_id = JWTUtils.fetch_user_id(request)
        filters = Q()

        filters &= ~Q(
            user_circle_link_circle__accepted=1,
            user_circle_link_circle__user_id=user_id,
        )

        if district_id := request.data.get("district_id"):
            filters &= Q(org__district_id=district_id)
        if org_id := request.data.get("org_id"):
            filters &= Q(org_id=org_id)
        if interest_group_id := request.data.get("ig_id"):
            filters &= Q(ig_id=interest_group_id)

        if circle_code:
            if not LearningCircle.objects.filter(
                Q(circle_code=circle_code) | Q(name__icontains=circle_code)
            ).exists():
                return CustomResponse(
                    general_message="invalid circle code or Circle Name"
                ).get_failure_response()

            filters &= Q(circle_code=circle_code) | Q(name__icontains=circle_code)

        learning_queryset = LearningCircle.objects.filter(filters)

        learning_serializer = LearningCircleSerializer(learning_queryset, many=True)

        return CustomResponse(response=learning_serializer.data).get_success_response()


class LearningCircleJoinApi(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Learning Circle Join Api.",
        request=LearningCircleJoinSerializer,
        responses={200: LearningCircleJoinSerializer},
    )
    def post(self, request, circle_id):
        user_id = JWTUtils.fetch_user_id(request)

        user = User.objects.filter(id=user_id).first()

        full_name = f"{user.full_name}"
        serializer = LearningCircleJoinSerializer(
            data=request.data, context={"user_id": user_id, "circle_id": circle_id}
        )
        if serializer.is_valid():
            serializer.save()
            lead = UserCircleLink.objects.filter(
                circle_id=circle_id, lead=True
            ).first()
            if lead:
                NotificationUtils.insert_notification(
                    user=lead.user,
                    title="Member Request",
                    description=f"{full_name} has requested to join your learning circle",
                    button="View",
                    url=f"{settings.FR_DOMAIN_NAME}/api/v1/dashboard/lc/{circle_id}/{user_id}/",
                    created_by=user,
                )

            return CustomResponse(general_message="Request sent").get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()


class LearningCircleDetailsApi(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Learning Circle Details Api.",
        responses={200: inline_serializer("LcDetailsResponse", fields={
            "hasError": s.BooleanField(default=False),
            "statusCode": s.IntegerField(default=200),
            "message": s.DictField(),
            "response": inline_serializer("LcDetailsPayload", fields={
                "name": s.CharField(),
                "circle_code": s.CharField(),
                "note": s.CharField(allow_null=True),
                "meet_time": s.CharField(allow_null=True),
                "meet_place": s.CharField(allow_null=True),
                "day": s.CharField(allow_null=True),
                "college": s.CharField(allow_null=True),
                "members": s.ListField(child=s.DictField()),
                "pending_members": s.ListField(child=s.DictField()),
                "rank": s.IntegerField(allow_null=True),
                "total_karma": s.IntegerField(),
                "is_lead": s.BooleanField(),
                "is_member": s.BooleanField(),
                "ig_id": s.CharField(),
                "ig_name": s.CharField(),
                "ig_code": s.CharField(),
                "previous_meetings": s.ListField(child=s.DictField()),
            }),
        })},
    )
    def get(self, request, circle_id, member_id=None):
        user_id = JWTUtils.fetch_user_id(request)

        if not is_valid_learning_circle(circle_id):
            return CustomResponse(
                general_message="invalid learning circle"
            ).get_failure_response()

        if not is_learning_circle_member(user_id, circle_id):
            return CustomResponse(
                general_message="unauthorized access"
            ).get_failure_response()

        learning_circle = LearningCircle.objects.filter(id=circle_id).first()

        serializer = LearningCircleDetailsSerializer(
            learning_circle,
            many=False,
            context={"user_id": user_id, "circle_id": circle_id},
        )

        return CustomResponse(response=serializer.data).get_success_response()

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Learning Circle Details Api.",
        responses={200: LearningCircleUpdateSerializer},
    )
    def post(self, request, member_id, circle_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle = LearningCircle.objects.filter(id=circle_id).first()
        is_creator = circle and circle.created_by_id == user_id
        is_lead = UserCircleLink.objects.filter(
            circle_id=circle_id, user_id=user_id, lead=True, accepted=True
        ).exists()
        if not is_creator and not is_lead:
            return CustomResponse(
                general_message="Only circle leads can remove members"
            ).get_failure_response()

        learning_circle_link = UserCircleLink.objects.filter(
            user_id=member_id, circle_id=circle_id
        ).first()

        if learning_circle_link is None:
            return CustomResponse(
                general_message="User not part of circle"
            ).get_failure_response()

        serializer = LearningCircleUpdateSerializer()
        serializer.destroy(learning_circle_link)

        return CustomResponse(
            general_message="Removed successfully"
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Partially update Learning Circle Details Api.",
        responses={200: LearningCircleUpdateSerializer},
    )
    def patch(self, request, member_id, circle_id):
        user_id = JWTUtils.fetch_user_id(request)

        if (
            not UserCircleLink.objects.filter(
                user_id=member_id, circle_id=circle_id
            ).exists()
            or not LearningCircle.objects.filter(id=circle_id).exists()
        ):
            return CustomResponse(
                general_message="Learning Circle Not Available"
            ).get_failure_response()

        learning_circle_link = UserCircleLink.objects.filter(
            user_id=member_id, circle_id=circle_id
        ).first()

        if learning_circle_link.accepted is not None:
            return CustomResponse(
                general_message="Already evaluated"
            ).get_failure_response()

        serializer = LearningCircleUpdateSerializer(
            learning_circle_link, data=request.data, context={"user_id": user_id}
        )

        if serializer.is_valid():
            serializer.save()
            is_accepted = request.data.get("is_accepted")
            user = User.objects.filter(id=member_id).first()

            if is_accepted == "1":
                NotificationUtils.insert_notification(
                    user,
                    title="Request approved",
                    description="You request to join the learning circle has been approved",
                    button="View",
                    url=f"{settings.FR_DOMAIN_NAME}/api/v1/dashboard/lc/{circle_id}/",
                    created_by=User.objects.filter(id=user_id).first(),
                )
            else:
                NotificationUtils.insert_notification(
                    user,
                    title="Request rejected",
                    description="You request to join the learning circle has been rejected",
                    button=None,
                    url=None,
                    created_by=User.objects.filter(id=user_id).first(),
                )

            return CustomResponse(
                general_message="Approved successfully"
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Update Learning Circle Details Api.",
        responses={200: LearningCircleNoteSerializer},
    )
    def put(self, request, circle_id):
        learning_circle = LearningCircle.objects.filter(id=circle_id).first()
        serializer = LearningCircleNoteSerializer(learning_circle, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(
                general_message="Note updated successfully"
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    @extend_schema(tags=['Dashboard - Lc'], description="Delete Learning Circle Details Api.",
        responses={200: OpenApiResponse(description="Success — returns message: Leadership transferred | Learning Circle Deleted | Left")},
    )
    def delete(self, request, circle_id):
        user_id = JWTUtils.fetch_user_id(request)
        usr_circle_link = UserCircleLink.objects.filter(
            circle__id=circle_id, user__id=user_id
        ).first()

        if not usr_circle_link:
            return CustomResponse(
                general_message="User not part of circle"
            ).get_failure_response()

        if usr_circle_link.lead:
            if (
                next_lead := UserCircleLink.objects.filter(
                    circle__id=circle_id, accepted=1
                )
                .exclude(user__id=user_id)
                .order_by("accepted_at")
                .first()
            ):
                next_lead.lead = True
                next_lead.save()
                usr_circle_link.delete()
                return CustomResponse(
                    general_message="Leadership transferred"
                ).get_success_response()

        usr_circle_link.delete()

        if not UserCircleLink.objects.filter(circle__id=circle_id).exists():
            # A circle whose session a campus submission claims is kept, even empty:
            # deleting it would break that submission.
            if campus_score_guards.circle_linked(circle_id):
                return CustomResponse(general_message="Left").get_success_response()
            if learning_circle := LearningCircle.objects.filter(id=circle_id).first():
                learning_circle.delete()
                return CustomResponse(
                    general_message="Learning Circle Deleted"
                ).get_success_response()

        return CustomResponse(general_message="Left").get_success_response()


# class SingleReportDetailAPI(APIView):
#     def get(self, request, circle_id, report_id=None):
#         circle_meeting_log = CircleMeetingLog.objects.get(id=report_id)

#         serializer = MeetRecordsCreateEditDeleteSerializer(
#             circle_meeting_log, many=False
#         )

#         return CustomResponse(response=serializer.data).get_success_response()

#     def post(self, request, circle_id):
#         user_id = JWTUtils.fetch_user_id(request)
#         time = request.data.get("time")

#         serializer = MeetRecordsCreateEditDeleteSerializer(
#             data=request.data,
#             context={"user_id": user_id, "circle_id": circle_id, "time": time},
#         )
#         if serializer.is_valid():
#             circle_meet_log = serializer.save()

#             return CustomResponse(
#                 general_message=f"Meet scheduled at {circle_meet_log.meet_time}"
#             ).get_success_response()

#         return CustomResponse(message=serializer.errors).get_failure_response()

# def patch(self, request, circle_id):
#     user_id = JWTUtils.fetch_user_id(request)
#
#     learning_circle = LearningCircle.objects.filter(
#         id=circle_id
#     ).first()
#
#     serializer = MeetRecordsCreateEditDeleteSerializer(
#         learning_circle,
#         data=request.data,
#         context={
#             'user_id': user_id
#         }
#     )
#     if serializer.is_valid():
#         serializer.save()
#
#         return CustomResponse(
#             general_message='Meet updated successfully'
#         ).get_success_response()
#
#     return CustomResponse(
#         message=serializer.errors
#     ).get_failure_response()


class LearningCircleLeadTransfer(APIView):
    @extend_schema(tags=['Dashboard - Lc'], description="Partially update Learning Circle Lead Transfer.",
        responses={200: OpenApiResponse(description="Success — message: Lead transferred successfully")},
    )
    def patch(self, request, circle_id, new_lead_id):
        user_id = JWTUtils.fetch_user_id(request)

        user_circle_link = UserCircleLink.objects.filter(
            circle__id=circle_id, user__id=user_id
        ).first()

        new_lead_circle_link = UserCircleLink.objects.filter(
            circle__id=circle_id, user__id=new_lead_id
        ).first()

        if not LearningCircle.objects.filter(id=circle_id).exists():
            return CustomResponse(
                general_message="Learning Circle not found"
            ).get_failure_response()

        if user_circle_link is None or user_circle_link.lead != 1:
            return CustomResponse(
                general_message="User is not lead"
            ).get_failure_response()

        if new_lead_circle_link is None:
            return CustomResponse(
                general_message="New lead not found in the circle"
            ).get_failure_response()

        user_circle_link.lead = None
        new_lead_circle_link.lead = 1
        user_circle_link.save()
        new_lead_circle_link.save()

        return CustomResponse(
            general_message="Lead transferred successfully"
        ).get_success_response()


class LearningCircleInviteLeadAPI(APIView):
    @extend_schema(tags=['Dashboard - Lc'], description="Create Learning Circle Invite Lead.",
        responses={200: OpenApiResponse(description="Success — message: User Invited")},
    )
    def post(self, request):
        circle_id = request.POST.get("lc")
        muid = request.POST.get("muid")
        user_id = JWTUtils.fetch_user_id(request)
        usr_circle_link = UserCircleLink.objects.filter(
            circle__id=circle_id, user__id=user_id
        ).first()
        if not usr_circle_link:
            return CustomResponse(
                general_message="User not part of circle"
            ).get_failure_response()
        if usr_circle_link.lead:
            user = User.objects.filter(muid=muid).first()
            if not user:
                return CustomResponse(
                    general_message="Muid is Invalid"
                ).get_failure_response()
            # send_template_mail(
            #     context=user,
            #     subject="LC µFAM IS HERE!",
            #     address=["user_registration.html"],
            # )
            send_mail(
                "LC Invite",
                "Join our lc",
                settings.FROM_MAIL,
                [user.email],
                fail_silently=False,
            )
            return CustomResponse(general_message="User Invited").get_success_response()

        return CustomResponse(
            general_message="Only circle leads can invite users"
        ).get_failure_response()


class LearningCircleInviteMemberAPI(APIView):
    """
    Invite a member to a learning circle.
    """

    @extend_schema(tags=['Dashboard - Lc'], description="Create Learning Circle Invite Member.",
        responses={200: OpenApiResponse(description="Success — message: User Invited")},
    )
    def post(self, request, circle_id, muid):
        """
        POST request to invite a member to a learning circle.
        :param request: Request object.
        :param circle_id: Learning circle id.
        :param muid: Muid of the user.
        """
        user = User.objects.filter(muid=muid).first()
        if not user:
            return CustomResponse(
                general_message="Muid is Invalid"
            ).get_failure_response()

        user_circle_link = UserCircleLink.objects.filter(
            circle__id=circle_id, user__id=user.id
        ).first()

        if user_circle_link:
            if user_circle_link.accepted:
                return CustomResponse(
                    general_message="User already part of circle"
                ).get_failure_response()

            elif user_circle_link.is_invited:
                return CustomResponse(
                    general_message="User already invited"
                ).get_failure_response()

        receiver_email = user.email
        html_address = ["lc_invitation.html"]
        inviter = User.objects.filter(id=JWTUtils.fetch_user_id(request)).first()
        inviter_name = inviter.full_name
        context = {
            "circle_name": LearningCircle.objects.filter(id=circle_id).first().name,
            "inviter_name": inviter_name,
            "circle_id": circle_id,
            "muid": muid,
            "email": receiver_email,
        }
        status = send_template_mail(
            context=context,
            subject="MuLearn - Invitation to learning circle",
            address=html_address,
        )

        if status == 1:
            UserCircleLink.objects.create(
                id=uuid.uuid4(),
                circle_id=circle_id,
                user=user,
                is_invited=True,
                accepted=None,
                created_at=DateTimeUtils.get_current_utc_time(),
            )

            return CustomResponse(general_message="User Invited").get_success_response()

        return CustomResponse(general_message="Mail not sent").get_failure_response()


class LearningCircleInvitationStatus(APIView):
    """
    API to update the invitation status
    """

    @extend_schema(tags=['Dashboard - Lc'], description="Create Learning Circle Invitation Status.",
        responses={200: OpenApiResponse(description="Success — redirects to FR_DOMAIN/dashboard/learning-circle/ on acceptance, or message: User rejected invitation on rejection")},
    )
    def post(self, request, circle_id, muid, status):
        """
        PUT request to accept the invitation to join the learning circle, by adding the user data to the lc
        :param request: Request object.
        :param muid: Muid of the user.
        :param circle_id: Learning circle id.
        :param status: Status of the invitation.
        """
        user = User.objects.filter(muid=muid).first()
        if not user:
            return CustomResponse(
                general_message="Muid is Invalid"
            ).get_failure_response()

        user_circle_link = UserCircleLink.objects.filter(
            circle__id=circle_id, user__id=user.id
        ).first()

        if not user_circle_link:
            return CustomResponse(
                general_message="User not invited"
            ).get_failure_response()

        if status == "accepted":
            user_circle_link.accepted = True
            user_circle_link.accepted_at = DateTimeUtils.get_current_utc_time()
            user_circle_link.save()

            return redirect(f"{settings.FR_DOMAIN_NAME}/dashboard/learning-circle/")

        elif status == "rejected":
            user_circle_link.delete()

            return CustomResponse(
                general_message="User rejected invitation"
            ).get_failure_response()


class ScheduleMeetAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Update Schedule Meet.",
        responses={200: ScheduleMeetingSerializer},
    )
    def put(self, request, circle_id):
        learning_circle = LearningCircle.objects.filter(id=circle_id).first()

        serializer = ScheduleMeetingSerializer(learning_circle, data=request.data)
        if serializer.is_valid():
            data = serializer.save()

            return CustomResponse(
                general_message=f"meet scheduled on {data.meet_time}"
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()


class IgTaskDetailsAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Ig Task Details.",
        responses={200: IgTaskDetailsSerializer},
    )
    def get(self, request, circle_id):
        task_list = TaskList.objects.filter(
            ig__learning_circle_ig__id=circle_id,
            is_deleted=False,
        ).order_by("level__level_order")
        serializer = IgTaskDetailsSerializer(
            task_list,
            many=True,
        )
        serialized_data = serializer.data
        grouped_tasks = defaultdict(list)
        for task in serialized_data:
            task_level = task["task_level"]
            task.pop("task_level")
            grouped_tasks[f"Level {task_level}"].append(task)
        grouped_tasks_dict = dict(grouped_tasks)
        return CustomResponse(response=grouped_tasks_dict).get_success_response()


class AddMemberAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Add Member.",
        request=AddMemberSerializer,
        responses={200: AddMemberSerializer},
    )
    def post(self, request, circle_id):
        muid = request.data.get("muid")

        user = User.objects.filter(muid=muid).first()
        if not user:
            return CustomResponse(general_message="invalid user").get_failure_response()

        serializer = AddMemberSerializer(
            data=request.data,
            context={
                "user": user,
                "muid": muid,
                "circle_id": circle_id,
            },
        )
        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                general_message="user added successfully"
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()


class ValidateUserMeetCreateAPI(APIView):
    @extend_schema(tags=['Dashboard - Lc'], description="Retrieve Validate User Meet Create.",
        responses={200: OpenApiResponse(description="Success — message: success (circle is eligible for a new meet today)")},
    )
    def get(self, request, circle_id):
        user_id = JWTUtils.fetch_user_id(request)

        if not is_valid_learning_circle(circle_id):
            return CustomResponse(
                general_message="invalid learning circle"
            ).get_failure_response()

        if not is_learning_circle_member(user_id, circle_id):
            return CustomResponse(
                general_message="unauthorized access"
            ).get_failure_response()

        today_date_time = DateTimeUtils.get_current_utc_time()

        start_of_day, end_of_day = get_today_start_end(today_date_time)
        start_of_week, end_of_week = get_week_start_end(today_date_time)

        if CircleMeetingLog.objects.filter(
            circle_id=circle_id, meet_time__range=(start_of_day, end_of_day)
        ).exists():
            return CustomResponse(
                general_message=f"Another meet already scheduled on {today_date_time.date()}"
            ).get_failure_response()

        if (
            CircleMeetingLog.objects.filter(
                circle_id=circle_id, meet_time__range=(start_of_week, end_of_week)
            ).count()
            >= 5
        ):
            return CustomResponse(
                general_message="you can create only 5 meeting in a week"
            ).get_failure_response()

        return CustomResponse(general_message="success").get_success_response()


class CircleMeetAPI(APIView):
    """
    Create a new meetup, and list all meeetups in an LC
    """

    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Circle Meet.",
        request=CircleMeetSerializer,
        responses={200: CircleMeetTasksSerializer},
    )
    def post(self, request, circle_id):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        if not user:
            return CustomResponse(general_message="Invalid user").get_failure_response()
        tasks = request.data.get("tasks")
        if not tasks or type(tasks) != list or len(tasks) < 1:
            return CustomResponse(
                general_message="At least one task is required to create a meetup"
            ).get_failure_response()
        # Unknown keys are rejected, so leave out "tasks"; it is validated below.
        meet_data = {key: value for key, value in request.data.items() if key != "tasks"}
        serializer = CircleMeetSerializer(
            data=meet_data, context={"user_id": user, "circle_id": circle_id}
        )
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()

        meet_id = str(uuid.uuid4())
        task_serializer = CircleMeetTasksSerializer(
            data=tasks, many=True, context={"meet_id": meet_id}
        )
        if not task_serializer.is_valid():
            # many=True gives a list of errors; CustomResponse needs a dict.
            return CustomResponse(
                message={"tasks": task_serializer.errors}
            ).get_failure_response()

        with transaction.atomic():
            circle_meet_log = serializer.save(id=meet_id)
            task_serializer.save()
        return CustomResponse(
            general_message=f"Meet scheduled at {circle_meet_log.meet_time}"
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Circle Meet.",
        responses={200: CircleMeetSerializer},
    )
    def get(self, request, circle_id):
        user_id = JWTUtils.fetch_user_id(request)
        now = DateTimeUtils.get_current_utc_time()
        up_coming_meeting = CircleMeetingLog.objects.filter(
            meet_time__gt=now,
            circle_id=circle_id,
            is_report_submitted=False,
        ).order_by("-created_at")
        report_pending = CircleMeetingLog.objects.filter(
            meet_time__lte=now,
            circle_id=circle_id,
            is_report_submitted=False,
        ).order_by("-created_at")
        past_meeting = CircleMeetingLog.objects.filter(
            circle_id=circle_id,
            is_report_submitted=True,
        ).order_by("-created_at")[:2]

        return CustomResponse(
            response={
                "meetups": CircleMeetSerializer(
                    up_coming_meeting, many=True, context={"user_id": user_id}
                ).data,
                "past": CircleMeetSerializer(past_meeting, many=True).data,
                "report_pending": CircleMeetSerializer(report_pending, many=True).data,
            }
        ).get_success_response()


class CircleMeetReportSubmitAPI(APIView):
    """
    Submit report for meetup
    """

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Circle Meet Report Submit.",
        request=MeetRecordsCreateEditDeleteSerializer,
        responses={200: MeetRecordsCreateEditDeleteSerializer},
    )
    def post(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        meet = CircleMeetingLog.objects.filter(id=meet_id).first()
        ratings = request.data.get("ratings")
        ratings = json.loads(ratings)
        if not ratings or type(ratings) != dict or len(ratings) < 1:
            return CustomResponse(
                general_message="Attendee ratings are required to submit the report"
            ).get_failure_response()
        if not user:
            return CustomResponse(general_message="Invalid user").get_failure_response()
        participant_count = CircleMeetAttendees.objects.filter(
            meet=meet, joined_at__isnull=False
        ).count()
        if participant_count < 2:
            return CustomResponse(
                general_message="Minimum 2 participants are required to submit the report"
            ).get_failure_response()
        for attendee_id, rating in ratings.items():
            CircleMeetAttendees.objects.filter(id=attendee_id).update(
                lc_member_rating=rating
            )
        serializer = MeetRecordsCreateEditDeleteSerializer(
            data=request.data,
            context={"user": user, "meet": meet},
        )
        if serializer.is_valid():
            serializer.create(serializer.validated_data)
            return CustomResponse(
                general_message=f"Report submitted successfully."
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()


class CircleMeetDetailAPI(APIView):
    """
    Get details of a meetup
    """

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Circle Meet Detail.",
        responses={200: CircleMeetDetailSerializer},
    )
    def get(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        meet = CircleMeetingLog.objects.filter(id=meet_id).first()
        if not user:
            return CustomResponse(general_message="Invalid user").get_failure_response()
        if not meet:
            return CustomResponse(
                general_message="Invalid meeting"
            ).get_failure_response()
        serializer = CircleMeetDetailSerializer(
            meet, many=False, context={"user_id": user_id}
        )
        return CustomResponse(response=serializer.data).get_success_response()


class CircleMeetListAPI(APIView):
    """
    List all meetups available
    """

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Circle Meet List.",
        responses={200: CircleMeetSerializer},
    )
    def get(self, request, is_user=None):
        if is_user:
            if not (user_id := JWTUtils.fetch_user_id(request)):
                return CustomResponse(
                    general_message="Unauthorized access"
                ).get_failure_response()
            circle_meets = CircleMeetingLog.objects.filter(
                id__in=CircleMeetAttendees.objects.filter(user_id=user_id)
                .only("meet_id")
                .values_list("meet_id", flat=True)
            )[:5]
            serializer = CircleMeetSerializer(
                circle_meets, many=True, context={"user_id": user_id}
            )
            return CustomResponse(response=serializer.data).get_success_response()
        meet_id = request.query_params.get("meet_id")
        if meet_id:
            circle_meets = CircleMeetingLog.objects.filter(id=meet_id).first()
            serializer = CircleMeetSerializer(circle_meets, many=False)
            return CustomResponse(response=serializer.data).get_success_response()
        circle_meets = (
            CircleMeetingLog.objects.filter(
                meet_time__gte=DateTimeUtils.get_current_utc_time()
                - timedelta(minutes=30),
                is_report_submitted=False,
            )
            .order_by("-created_at")
            .select_related("circle", "circle__org", "circle__ig")
        )
        filters = Q()
        if district_id := request.query_params.get("district_id"):
            filters &= Q(circle__org__district_id=district_id)
        if category := request.query_params.get("category"):
            filters &= Q(circle__ig__category=category)
        if ig := request.query_params.get("ig_id"):
            filters &= Q(circle__ig_id=ig)
        try:
            user_id = JWTUtils.fetch_user_id(request)
            filters &= Q(circle__user_circle_link_circle__user_id=user_id) | Q(
                is_public=True
            )
        except Exception as e:
            filters &= Q(is_public=True)
        circle_meets = circle_meets.filter(filters).distinct()
        serializer = CircleMeetSerializer(circle_meets, many=True)
        return CustomResponse(response=serializer.data).get_success_response()


class CircleMeetInterestedAPI(APIView):
    """
    Show interest to join a meetup
    """

    @extend_schema(tags=['Dashboard - Lc'], description="Create Circle Meet Interested.",
        responses={200: CircleMeetSerializer},
    )
    def post(self, request, meet_id):
        notes = request.data.get("notes")
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        meet = CircleMeetingLog.objects.filter(id=meet_id).first()
        if not user:
            return CustomResponse(general_message="Invalid user").get_failure_response()
        if not meet:
            return CustomResponse(
                general_message="Invalid meeting"
            ).get_failure_response()
        if CircleMeetAttendees.objects.filter(meet=meet, user=user).exists():
            return CustomResponse(
                general_message="You are already interested in this meetup"
            ).get_failure_response()
        if (
            meet.max_attendees > 0
            and CircleMeetAttendees.objects.filter(meet=meet).count()
            >= meet.max_attendees
        ):
            return CustomResponse(
                general_message="This meetup reached the maximum, number of attendees"
            ).get_failure_response()
        CircleMeetAttendees.objects.create(
            id=uuid.uuid4(),
            meet=meet,
            user=user,
            note=notes,
            created_at=DateTimeUtils.get_current_utc_time(),
            updated_at=DateTimeUtils.get_current_utc_time(),
        )
        return CustomResponse(
            general_message=f"Interest shown successfully. You can join the meetup when it starts."
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Lc'], description="Delete Circle Meet Interested.",
        responses={200: CircleMeetSerializer},
    )
    def delete(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        meet = CircleMeetingLog.objects.filter(id=meet_id).first()
        if not user:
            return CustomResponse(general_message="Invalid user").get_failure_response()
        if not meet:
            return CustomResponse(
                general_message="Invalid meeting"
            ).get_failure_response()
        CircleMeetAttendees.objects.filter(meet=meet, user=user).delete()
        return CustomResponse(
            general_message=f"Interest removed successfully."
        ).get_success_response()


class CircleMeetJoinAPI(APIView):
    """
    Join a meetup
    """

    @extend_schema(tags=['Dashboard - Lc'], description="Create Circle Meet Join.",
        responses={200: CircleMeetSerializer},
    )
    def post(self, request, meet_code_id):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        filter = (Q(meet_code=meet_code_id) | Q(id=meet_code_id)) & Q(
            is_report_submitted=False
        )
        meet = CircleMeetingLog.objects.filter(filter).first()
        if not user:
            return CustomResponse(general_message="Invalid user").get_failure_response()
        if not meet:
            return CustomResponse(
                general_message="Invalid meeting code"
            ).get_failure_response()
        if not is_learning_circle_member(user_id, meet.circle_id_id):
            return CustomResponse(
                general_message="You must be an accepted member of the learning circle to join"
            ).get_failure_response()
        attendee = CircleMeetAttendees.objects.filter(meet=meet, user=user).first()
        award_karma = False
        if attendee:
            if attendee.joined_at:
                return CustomResponse(
                    general_message="You are already joined in this meetup"
                ).get_failure_response()
            attendee.joined_at = DateTimeUtils.get_current_utc_time()
            attendee.save()
            award_karma = True
        else:
            attendee = CircleMeetAttendees.objects.create(
                id=uuid.uuid4(),
                meet=meet,
                user=user,
                joined_at=DateTimeUtils.get_current_utc_time(),
                created_at=DateTimeUtils.get_current_utc_time(),
                updated_at=DateTimeUtils.get_current_utc_time(),
            )
            award_karma = True
        task = TaskList.objects.filter(
            hashtag=Lc.MEET_JOIN_HASHTAG.value, is_deleted=False
        ).first()
        KarmaActivityLog.objects.create(
            id=uuid.uuid4(),
            user_id=attendee.user_id,
            karma=Lc.MEET_JOIN_KARMA.value,
            task=task,
            updated_by=user,
            created_by=user,
            appraiser_approved=True,
            peer_approved=True,
            appraiser_approved_by=user,
            peer_approved_by=user,
            task_message_id="AUTO_APPROVED",
            lobby_message_id="AUTO_APPROVED",
            dm_message_id="AUTO_APPROVED",
        )
        wallet = Wallet.objects.filter(user_id=user_id).first()
        wallet.karma += Lc.MEET_JOIN_KARMA.value
        wallet.karma_last_updated_at = DateTimeUtils.get_current_utc_time()
        wallet.updated_at = DateTimeUtils.get_current_utc_time()
        wallet.save()
        return CustomResponse(
            general_message=f"Joined in the meetup successfully."
        ).get_success_response()


class CircleMeetAttendeesListAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Retrieve Circle Meet Attendees List.",
        responses={200: CircleAttendeeReportSerializer},
    )
    def get(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        if meet_id:
            attendee_rows = list(
                CircleMeetAttendees.objects.filter(
                    meet_id=meet_id, joined_at__isnull=False
                )
                .select_related("user")
                .values_list(
                    "id",
                    "user__full_name",
                    "user_id",
                    "user__muid",
                    "report",
                )
                .distinct()
            )
            users_by_id = {
                u.id: u
                for u in User.objects.filter(
                    id__in=[row[2] for row in attendee_rows]
                )
            }
            attendees = [
                {
                    "attendee_id": attendee[0],
                    "fullname": attendee[1],
                    "profile_pic": users_by_id[attendee[2]].profile_pic
                    if attendee[2] in users_by_id
                    else None,
                    "muid": attendee[3],
                    "proof_of_work": CircleAttendeeReportSerializer(
                        CircleMeetAttendeeReport.objects.filter(
                            attendee_id=attendee[0], meet_task__meet_id=meet_id
                        ),
                        many=True,
                    ).data,
                    "report": attendee[4],
                }
                for attendee in attendee_rows
            ]
            return CustomResponse(response=attendees).get_success_response()
        return CustomResponse(general_message="Invalid meeting").get_failure_response()


class CircleAttendeeReportAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Lc'], description="Create Circle Attendee Report.",
        responses={200: CircleAttendeeReportSerializer},
    )
    def post(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        if not (meet := CircleMeetingLog.objects.filter(id=meet_id).first()):
            return CustomResponse(
                general_message="Invalid meeting"
            ).get_failure_response()
        if not (report := request.data.get("report")):
            return CustomResponse(
                general_message="Report is required."
            ).get_failure_response()
        if not (
            attendee := CircleMeetAttendees.objects.filter(
                meet_id=meet_id, user_id=user_id
            ).first()
        ):
            return CustomResponse(
                general_message="You are not part of this meetup."
            ).get_failure_response()
        if attendee.is_report_submitted:
            return CustomResponse(
                general_message="You have already submitted the report."
            ).get_failure_response()
        task_count = (
            CircleMeetAttendeeReport.objects.select_related("meet_task__meet")
            .filter(attendee=attendee, meet_task__meet=meet)
            .count()
        )
        if task_count < 1:
            return CustomResponse(
                general_message="You must complete atleast one task listed in the meetup."
            ).get_failure_response()
        attendee.is_report_submitted = True
        attendee.report = report
        attendee.save()
        return CustomResponse(
            general_message="Report submitted successfully."
        ).get_success_response()


class CircleMeetTaskPOWAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Lc'],
        description="Create Circle Meet Task P O W.",
        request=CircleAttendeeReportSerializer,
        responses={200: CircleAttendeeReportSerializer},
    )
    def post(self, request, meet_id, task_id):
        user_id = JWTUtils.fetch_user_id(request)
        if not (CircleMeetingLog.objects.filter(id=meet_id).exists()):
            return CustomResponse(
                general_message="Invalid meeting"
            ).get_failure_response()
        if not (CircleMeetTasks.objects.filter(id=task_id).exists()):
            return CustomResponse(general_message="Invalid task").get_failure_response()
        if not (
            attendee := CircleMeetAttendees.objects.filter(
                meet_id=meet_id, user_id=user_id, joined_at__isnull=False
            ).first()
        ):
            return CustomResponse(
                general_message="You are not part of this meetup."
            ).get_failure_response()
        if CircleMeetAttendeeReport.objects.filter(
            meet_task_id=task_id, attendee=attendee
        ).exists():
            return CustomResponse(
                general_message="You have already submitted the proof of work."
            ).get_failure_response()
        serializer = CircleAttendeeReportSerializer(
            data=request.data,
            context={"attendee": attendee},
        )
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(
                general_message="Proof of work submitted successfully."
            ).get_success_response()
        return CustomResponse(
            general_message="Invalid proof of work.",
            response=serializer.errors,
        ).get_failure_response()


class CircleMeetVerifyAPI(APIView):
    permission_classes = [CustomizePermission]

    @role_required(
        roles=[
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.DISCORD_MANAGER.value,
            RoleType.APPRAISER.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Lc'], description="Retrieve Circle Meet Verify.",
        responses={200: CircleMeetSerializer},
    )
    def get(self, request):
        unverified_meets = CircleMeetingLog.objects.select_related("circle").filter(
            is_report_submitted=True, is_verified=False
        )
        serializer = CircleMeetBasicDetails(unverified_meets, many=True)
        return CustomResponse(response=serializer.data).get_success_response()

    @role_required(
        roles=[
            RoleType.ADMIN.value,
            RoleType.FELLOW.value,
            RoleType.DISCORD_MANAGER.value,
            RoleType.APPRAISER.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Lc'], description="Create Circle Meet Verify.",
        responses={200: CircleMeetSerializer},
    )
    def post(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        attendees_karma = request.data.get("attendees_karma")
        if (
            not attendees_karma
            or type(attendees_karma) != dict
            or len(attendees_karma) < 1
        ):
            return CustomResponse(
                general_message="Attendee karma is required to verify the meetup."
            ).get_failure_response()
        if not (meet := CircleMeetingLog.objects.filter(id=meet_id).first()):
            return CustomResponse(
                general_message="Invalid meeting"
            ).get_failure_response()
        if not (user := User.objects.filter(id=user_id).first()):
            return CustomResponse(general_message="Invalid user").get_failure_response()
        if meet.is_verified:
            return CustomResponse(
                general_message="This meetup is already verified."
            ).get_failure_response()
        attendees_karma = request.data.get("attendees_karma")
        task = TaskList.objects.filter(
            hashtag=Lc.VERIFY_HASHTAG.value, is_deleted=False
        ).first()
        kal_logs = []
        for attendee_id, karma in attendees_karma.items():
            if not (
                attendee := CircleMeetAttendees.objects.filter(
                    id=attendee_id, meet=meet
                ).first()
            ):
                return CustomResponse(
                    general_message="Invalid attendee."
                ).get_failure_response()
            if not (karma := int(karma)):
                return CustomResponse(
                    general_message="Invalid karma."
                ).get_failure_response()
            if karma > Lc.MAX_KARMA.value:
                return CustomResponse(
                    general_message=f"Karma should not be more than {Lc.MAX_KARMA.value}."
                ).get_failure_response()
            attendee.karma_given = karma
            kal_logs.append(
                KarmaActivityLog(
                    id=uuid.uuid4(),
                    user_id=attendee.user_id,
                    karma=karma,
                    task=task,
                    updated_by=user,
                    created_by=user,
                    appraiser_approved=True,
                    peer_approved=True,
                    appraiser_approved_by=user,
                    peer_approved_by=user,
                    task_message_id="AUTO_APPROVED",
                    lobby_message_id="AUTO_APPROVED",
                    dm_message_id="AUTO_APPROVED",
                )
            )
            attendee.save()
        meet.is_verified = True
        meet.save()
        KarmaActivityLog.objects.bulk_create(kal_logs)
        return CustomResponse(
            general_message="Meetup verified successfully."
        ).get_success_response()
