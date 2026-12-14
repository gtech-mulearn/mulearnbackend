import csv
import gzip
from datetime import timedelta
import uuid

import requests
from django.db import transaction
from django.db.models import Count, Sum, Q
from django.http import HttpResponse
from rest_framework.views import APIView

from db.learning_circle import (
    LearningCircle,
    CircleMeetingLog,
    CircleMeetingAttendees,
    UserCircleLink,
)
from db.task import KarmaActivityLog
from db.user import UserDomains, User
from django.conf import settings
from api.notification.broadcast_utils import BroadcastUtils
from api.notification.service import NotificationService
from api.notification.types import NotificationType
from api.notification.audience import Audience
from utils.karma import add_karma, remove_karma
from utils.utils import CommonUtils
from utils.permission import CustomizePermission, JWTUtils, OptionalAuthentication
from utils.response import CustomResponse
from utils.types import Lc
from utils.utils import DateTimeUtils, generate_code
from .learningcircle_serializer import (
    CircleInviteSerializer,
    CircleInviteStatusSerializer,
    CircleJoinRequestSerializer,
    CircleMeetingLogCreateEditSerializer,
    CircleMeetupInfoSerializer,
    CircleMeetupMinSerializer,
    CircleMeetupPublicSerializer,
    CircleSentInvitesSerializer,
    LearningCircleCreateEditSerialzier,
    LearningCircleDetailSerializer,
    LearningCircleListMinSerializer,
    UserCircleListSerializer,
)
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from rest_framework import serializers as s



class LearningCircleView(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Learning Circle.",
        responses={200: LearningCircleDetailSerializer},
    )
    def get(self, request, circle_id: str = None):
        user_id = JWTUtils.fetch_user_id(request)
        if circle_id:
            learning_circle = LearningCircle.objects.select_related("ig", "org", "created_by").annotate(
                total_members=Count('user_circle_link_circle', filter=Q(user_circle_link_circle__accepted=True))
            ).get(id=circle_id)
            serializer = LearningCircleDetailSerializer(learning_circle)
            return CustomResponse(
                general_message="Learning Circle fetched successfully",
                response={**serializer.data},
            ).get_success_response()
        learning_circles = (
            LearningCircle.objects.all()
            .annotate(
                total_members=Count('user_circle_link_circle', filter=Q(user_circle_link_circle__accepted=True))
            )
            .order_by("-created_at", "-updated_at")
            .select_related("ig", "org", "created_by")
        )

        ig_id = request.query_params.get("ig")
        if ig_id:
            learning_circles = learning_circles.filter(ig_id=ig_id)

        status = request.query_params.get("status")
        if status:
            if status == "joined":
                joined_ids = UserCircleLink.objects.filter(
                    user_id=user_id, accepted=True
                ).values_list("circle_id", flat=True)
                learning_circles = learning_circles.filter(id__in=joined_ids)
            elif status == "pending":
                pending_ids = UserCircleLink.objects.filter(
                    user_id=user_id, accepted__isnull=True
                ).values_list("circle_id", flat=True)
                learning_circles = learning_circles.filter(id__in=pending_ids)
            elif status == "not_joined":
                member_ids = UserCircleLink.objects.filter(
                    user_id=user_id,
                ).filter(
                    Q(accepted=True) | Q(accepted__isnull=True)
                ).values_list("circle_id", flat=True)
                learning_circles = learning_circles.exclude(id__in=member_ids)

        paginated_queryset = CommonUtils.get_paginated_queryset(
            learning_circles,
            request,
            search_fields=["title"],
        )
        page = paginated_queryset.get("queryset")
        page_circle_ids = [c.id for c in page]
        joined_circle_ids = set(
            UserCircleLink.objects.filter(
                user_id=user_id,
                accepted=True,
                circle_id__in=page_circle_ids,
            ).values_list("circle_id", flat=True)
        )
        pending_circle_ids = set(
            UserCircleLink.objects.filter(
                user_id=user_id,
                accepted__isnull=True,
                circle_id__in=page_circle_ids,
            ).values_list("circle_id", flat=True)
        )

        # One query for the whole page: leads first, then earliest accepted, capped
        # at 4 per circle in Python (SQL can't easily cap rows per group here).
        member_info_map = {}
        member_links = (
            UserCircleLink.objects.filter(
                circle_id__in=page_circle_ids,
                accepted=True,
            )
            .select_related("user")
            .order_by("circle_id", "-lead", "accepted_at")
        )
        for link in member_links:
            previews = member_info_map.setdefault(link.circle_id, [])
            if len(previews) >= 4:
                continue
            previews.append(
                {
                    "id": link.user.id,
                    "full_name": link.user.full_name,
                    "profile_pic": link.user.profile_pic,
                }
            )

        serializer = LearningCircleListMinSerializer(
            page,
            many=True,
            context={
                "user_id": user_id,
                "joined_circle_ids": joined_circle_ids,
                "pending_circle_ids": pending_circle_ids,
                "member_info_map": member_info_map,
            },
        )
        return CustomResponse().paginated_response(
            data=serializer.data,
            pagination=paginated_queryset.get("pagination"),
        )

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Learning Circle.",
        responses={200: LearningCircleDetailSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        serializer = LearningCircleCreateEditSerialzier(
            data=request.data, context={"user_id": user_id}
        )
        if not serializer.is_valid():
            return CustomResponse(
                general_message="Learning Circle creation failed",
                response=serializer.errors,
            ).get_failure_response()
        result = serializer.save()
        add_karma(
            user_id, Lc.MEET_CREATE_HASHTAG.value, user_id, Lc.MEET_CREATE_KARMA.value
        )

        # Broadcast new LC creation to all campus members (if the circle belongs to a campus)
        creator = User.objects.filter(id=user_id).first()
        if creator and result.org_id:
            BroadcastUtils.create_broadcast(
                title='New Learning Circle Created',
                description=f'A new Learning Circle "{result.title}" has been formed in your campus!',
                target_type='campus',
                target_id=result.org_id,
                created_by=creator,
                expiry_key='lc_created',
                url=f'/dashboard/learning-circle/',
            )

        return CustomResponse(
            general_message="Learning Circle created successfully",
            response={"circle_id": result.id},
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Update Learning Circle.",
        responses={200: LearningCircleDetailSerializer},
    )
    def put(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        try:
            learning_circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(
            general_message="Learning Circle not found"
        ).get_failure_response()
        if learning_circle.created_by_id != user_id:
            return CustomResponse(
                general_message="You do not have permission to edit this Learning Circle"
            ).get_failure_response()
        serializer = LearningCircleCreateEditSerialzier(
            learning_circle,
            data=request.data,
            context={"user_id": user_id},
            partial=True,
        )
        if not serializer.is_valid():
            return CustomResponse(
                general_message="Learning Circle update failed",
                response=serializer.errors,
            ).get_failure_response()
            
        serializer.save()
    
        return CustomResponse(
            general_message="Learning Circle updated successfully"
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Delete Learning Circle.",
        responses={200: LearningCircleDetailSerializer},
    )
    def delete(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        try:
            learning_circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(
                general_message="Learning Circle not found"
            ).get_failure_response()
        if learning_circle.created_by_id != user_id:
            return CustomResponse(
                general_message="You do not have permission to delete this Learning Circle"
            ).get_failure_response()
        learning_circle.delete()
        return CustomResponse(
            general_message="Learning Circle deleted successfully"
        ).get_success_response()


class LearningCircleMeetingInfoAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Learning Circle Meeting Info.",
        responses={200: CircleMeetupInfoSerializer},
    )
    def get(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        meet = CircleMeetingLog.objects.filter(id=meet_id).select_related(
            "circle_id__ig", "created_by"
        ).first()
        if not meet:
            return CustomResponse(
                general_message="Meeting not found"
            ).get_failure_response()
        serializer = CircleMeetupInfoSerializer(meet, context={"user_id": user_id})
        return CustomResponse(
            general_message="Meeting fetched successfully",
            response=serializer.data,
        ).get_success_response()


class LearningCircleMeetingListView(APIView):
    authentication_classes = [OptionalAuthentication]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Learning Circle Meeting List.",
        responses={200: CircleMeetupMinSerializer},
    )
    def get(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request) if JWTUtils.is_logged_in(request) else None
        learning_circle = LearningCircle.objects.filter(id=circle_id).first()
        if not learning_circle:
            return CustomResponse(
                general_message="Learning Circle not found"
            ).get_failure_response()
        circle_meetings = (
            CircleMeetingLog.objects.filter(circle_id=learning_circle)
            .select_related("circle_id__ig", "circle_id__org", "created_by")
            .prefetch_related("circle_meeting_attendance_meet_id")
            .order_by("-meet_time")
        )
        paginated_queryset = CommonUtils.get_paginated_queryset(
            circle_meetings, request, search_fields=["title"]
        )
        serializer = CircleMeetupMinSerializer(
            paginated_queryset.get("queryset"), many=True, context={"user_id": user_id}
        )
        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )


class LearningCircleMeetingView(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Create Learning Circle Meeting.",
        request=CircleMeetingLogCreateEditSerializer,
        responses={200: CircleMeetingLogCreateEditSerializer},
    )
    def post(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(
                general_message="Learning Circle not found"
            ).get_failure_response()
        # Only the circle lead or creator may create meetings.
        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can create meetings"
            ).get_failure_response()
        meet_code = generate_code()
        request_data = request.data.copy()
        request_data['circle_id'] = circle_id
        serializer = CircleMeetingLogCreateEditSerializer(
            data=request_data, context={"user_id": user_id, "meet_code": meet_code}
        )
        if not serializer.is_valid():
            return CustomResponse(
                general_message="Circle Meeting creation failed",
                response=serializer.errors,
            ).get_failure_response()
        with transaction.atomic():
            serializer.save()
            NotificationService.dispatch(
                notif_type = NotificationType.LC_MEETING_SCHEDULED,
                audience   = Audience.lc_members(circle_id),
                context    = {
                    "lc_name":   circle.title,
                    "meet_time": serializer.instance.meet_time.strftime("%d %b %Y, %I:%M %p"),
                },
                entity_id  = str(circle_id),
                occurrence = str(serializer.instance.id),
                actor_id   = user_id,
            )
        return CustomResponse(
            general_message="Circle Meeting created successfully"
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Update Learning Circle Meeting.",
        responses={200: CircleMeetingLogCreateEditSerializer},
    )
    def put(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        circle = circle_meeting.circle_id
        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="You do not have permission to edit this Circle Meeting"
            ).get_failure_response()
        serializer = CircleMeetingLogCreateEditSerializer(
            circle_meeting,
            data=request.data,
            context={"user_id": user_id},
            partial=True,
        )
        if not serializer.is_valid():
            return CustomResponse(
                general_message="Circle Meeting update failed",
                response=serializer.errors,
            ).get_failure_response()
        serializer.save()
        return CustomResponse(
            general_message="Circle Meeting updated successfully"
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Delete Learning Circle Meeting.",
        responses={200: CircleMeetingLogCreateEditSerializer},
    )
    def delete(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        circle = circle_meeting.circle_id
        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="You do not have permission to delete this Circle Meeting"
            ).get_failure_response()
        circle_meeting.delete()
        return CustomResponse(
            general_message="Circle Meeting deleted successfully"
        ).get_success_response()


class LearningCircleRSVPAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Learning Circle R S V P.",
        responses={200: OpenApiResponse(description="RSVP registered successfully. No response body.")},
    )
    def post(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        if not _is_member_or_creator(circle_meeting.circle_id, user_id):
            return CustomResponse(
                general_message="Only circle members can RSVP to this meeting"
            ).get_failure_response()
        now = DateTimeUtils.get_current_utc_time()
        if circle_meeting.meet_time <= now:
            return CustomResponse(
                general_message="Meeting has already started"
            ).get_failure_response()
        if (
            circle_meeting.meet_time + timedelta(hours=circle_meeting.duration)
        ) <= now:
            return CustomResponse(
                general_message="Meeting has already ended"
            ).get_failure_response()
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()
        if attendee:
            return CustomResponse(
                general_message="You have already RSVP'd for the Circle Meeting"
            ).get_failure_response()
        CircleMeetingAttendees.objects.create(
            meet_id=circle_meeting,
            user_id_id=user_id,
            is_joined=False,
            joined_at=None,
        )
        return CustomResponse(
            general_message="You have successfully RSVP'd for the Circle Meeting"
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Remove Learning Circle RSVP. Allowed until 30 minutes before the meeting starts.",
        responses={200: OpenApiResponse(description="RSVP removed successfully. No response body.")},
    )
    def delete(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        if not _is_member_or_creator(circle_meeting.circle_id, user_id):
            return CustomResponse(
                general_message="Only circle members can modify RSVP for this meeting"
            ).get_failure_response()
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()
        if not attendee:
            return CustomResponse(
                general_message="You have not RSVP'd for this meeting"
            ).get_failure_response()
        if attendee.is_joined:
            return CustomResponse(
                general_message="Cannot remove RSVP after joining the meeting"
            ).get_failure_response()
        now = DateTimeUtils.get_current_utc_time()
        cutoff_time = circle_meeting.meet_time - timedelta(minutes=30)
        if now >= cutoff_time:
            return CustomResponse(
                general_message="Cannot remove RSVP within 30 minutes of the meeting start time"
            ).get_failure_response()
        attendee.delete()
        return CustomResponse(
            general_message="Your RSVP has been successfully removed"
        ).get_success_response()


class LearningCircleJoinAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Learning Circle Join.",
        responses={200: OpenApiResponse(description="Joined the meeting successfully. No response body.")},
    )
    def post(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        if not _is_member_or_creator(circle_meeting.circle_id, user_id):
            return CustomResponse(
                general_message="Only circle members can join this meeting"
            ).get_failure_response()
        now = DateTimeUtils.get_current_utc_time()
        if circle_meeting.meet_time > now:
            return CustomResponse(
                general_message="You can only join the Circle Meeting after it has started"
            ).get_failure_response()
        is_meet_ended = (
            circle_meeting.meet_time + timedelta(hours=circle_meeting.duration)
        ) <= now
        if is_meet_ended:
            return CustomResponse(
                general_message="The Circle Meeting has already ended"
            ).get_failure_response()

        meet_code = request.data.get("meet_code")

        if not meet_code or meet_code != circle_meeting.meet_code:
            return CustomResponse(
                general_message="Invalid Circle Meeting code"
            ).get_failure_response()

        is_joined = True
        joined_at = DateTimeUtils.get_current_utc_time()
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()

        if attendee:
            if attendee.is_joined:
                return CustomResponse(
                    general_message="You have already joined the Circle Meeting"
                ).get_failure_response()
            attendee.is_joined = is_joined
            attendee.joined_at = joined_at
            attendee.save()
        else:
            CircleMeetingAttendees.objects.create(
                meet_id=circle_meeting,
                user_id_id=user_id,
                is_joined=is_joined,
                joined_at=joined_at,
            )
        # Award join karma for both paths — RSVP-then-join and first-time direct
        # join — so the reward does not depend on whether the user RSVP'd first.
        add_karma(
            user_id, Lc.MEET_JOIN_HASHTAG.value, user_id, Lc.MEET_JOIN_KARMA.value
        )
        return CustomResponse(
            general_message=("You have successfully joined the Circle Meeting")
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Delete Learning Circle Join.",
        responses={200: OpenApiResponse(description="Removed from meetup attendee list. No response body.")},
    )
    def delete(self, request, meet_id: str):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()
        if not attendee:
            return CustomResponse(
                general_message="You have not joined the Circle Meeting"
            ).get_failure_response()
        if attendee.is_report_submitted:
            return CustomResponse(
                general_message="You have already submitted the report"
            ).get_failure_response()
        attendee.delete()
        return CustomResponse(
            general_message=("Removed for meetup attendee list.")
        ).get_success_response()


class LearningCircleAttendeeReportAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Retrieve Learning Circle Attendee Report.",
        responses={200: inline_serializer(
            "LearningCircleAttendeeReportGetResponse",
            fields={
                "report": s.CharField(allow_null=True, help_text="Attendee's report text"),
                "report_link": s.CharField(allow_null=True, help_text="URL link to the attendee's report"),
            },
        )},
    )
    def get(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()
        if not attendee or not attendee.is_joined:
            return CustomResponse(
                general_message="You have not joined the Circle Meeting"
            ).get_failure_response()
        if not attendee.is_report_submitted:
            return CustomResponse(
                general_message="You have not submitted the report"
            ).get_failure_response()
        return CustomResponse(
            general_message="Report fetched successfully",
            response={
                "report": attendee.report_text,
                "report_link": attendee.report_link,
            },
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Learning Circle Attendee Report.",
        responses={200: OpenApiResponse(description="Attendee report submitted successfully. No response body.")},
    )
    def post(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()
        if not attendee or not attendee.is_joined:
            return CustomResponse(
                general_message="You have not joined the Circle Meeting"
            ).get_failure_response()
        if attendee.is_report_submitted:
            return CustomResponse(
                general_message="You have already submitted the report"
            ).get_failure_response()
        report = request.data.get("report")
        report_link = request.data.get("report_link")
        if not report and not report_link:
            return CustomResponse(
                general_message="Please provide the report or report link"
            ).get_failure_response()
        attendee.is_report_submitted = True
        attendee.report_text = report
        attendee.report_link = report_link
        attendee.save()
        add_karma(
            user_id,
            Lc.ATTENDEE_REPORT_SUBMIT_HASHTAG.value,
            user_id,
            Lc.ATTENDEE_REPORT_SUBMIT_KARMA.value,
        )
        return CustomResponse(
            general_message="You have successfully submitted the report"
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Delete Learning Circle Attendee Report.",
        responses={200: OpenApiResponse(description="Attendee report deleted successfully. No response body.")},
    )
    def delete(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        attendee = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, user_id_id=user_id
        ).first()
        if not attendee or not attendee.is_joined:
            return CustomResponse(
                general_message="You have not joined the Circle Meeting"
            ).get_failure_response()
        if not attendee.is_report_submitted:
            return CustomResponse(
                general_message="You have not submitted the report"
            ).get_failure_response()
        if circle_meeting.is_report_submitted:
            return CustomResponse(
                general_message="The report has already been submitted by the Circle Meeting organizer"
            ).get_failure_response()
        with transaction.atomic():
            # Only the request that withdraws the report removes its karma. A second delete sent
            # meanwhile (a double click) waits on this row, then matches nothing and stops, so it
            # can't remove the award of an earlier meeting.
            withdrawn = CircleMeetingAttendees.objects.filter(
                id=attendee.id, is_report_submitted=True
            ).update(
                is_report_submitted=False,
                report_text=None,
                report_link=None,
                updated_at=DateTimeUtils.get_current_utc_time(),
            )
            if not withdrawn:
                return CustomResponse(
                    general_message="You have not submitted the report"
                ).get_failure_response()
            remove_karma(
                user_id,
                Lc.ATTENDEE_REPORT_SUBMIT_HASHTAG.value,
                Lc.ATTENDEE_REPORT_SUBMIT_KARMA.value,
                removed_by=user_id,
            )
        return CustomResponse(
            general_message="You have successfully deleted the report"
        ).get_success_response()


class LearningCircleReportAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Retrieve Learning Circle Report.",
        responses={200: inline_serializer(
            "LearningCircleReportGetResponse",
            fields={
                "is_report_submitted": s.BooleanField(help_text="Whether the meeting report has been submitted by the organizer"),
                "report": s.CharField(allow_null=True, help_text="Meeting report text submitted by the organizer"),
                "attendees": s.ListField(
                    child=inline_serializer(
                        "LearningCircleReportAttendeeItem",
                        fields={
                            "user_id": s.CharField(help_text="UUID of the attendee"),
                            "full_name": s.CharField(help_text="Full name of the attendee"),
                            "muid": s.CharField(help_text="Unique mulearn ID of the attendee"),
                            "is_lc_approved": s.BooleanField(allow_null=True, help_text="Whether the organizer approved this attendee's participation"),
                            "report": s.CharField(allow_null=True, help_text="Attendee's own report text"),
                            "report_link": s.CharField(allow_null=True, help_text="URL to the attendee's report"),
                        },
                    ),
                    help_text="List of attendees who joined the meeting",
                ),
            },
        )},
    )
    def get(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        circle = circle_meeting.circle_id
        if circle_meeting.created_by_id != user_id and not _is_lead_or_creator(
            circle, user_id
        ):
            return CustomResponse(
                general_message="You do not have permission to view the report"
            ).get_failure_response()
        attendees = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, is_joined=True
        ).select_related("user_id")
        return CustomResponse(
            general_message="Report fetched successfully",
            response={
                "is_report_submitted": circle_meeting.is_report_submitted,
                "report": circle_meeting.report_text,
                "attendees": [
                    {
                        "user_id": attendee.user_id_id,
                        "full_name": attendee.user_id.full_name,
                        "muid": attendee.user_id.muid,
                        "is_lc_approved": attendee.is_lc_approved,
                        "report": attendee.report_text,
                        "report_link": attendee.report_link,
                    }
                    for attendee in attendees
                ],
            },
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Learning Circle Report.",
        responses={200: OpenApiResponse(description="Meeting report submitted successfully. No response body.")},
    )
    def post(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        if circle_meeting.created_by_id != user_id:
            return CustomResponse(
                general_message="You do not have permission to submit the report"
            ).get_failure_response()
        if circle_meeting.is_report_submitted:
            return CustomResponse(
                general_message="The report has already been submitted"
            ).get_failure_response()
        attendees = request.data.get("attendees")
        if not attendees or len(attendees) < 2:
            return CustomResponse(
                general_message="Need minimum of 2 attendees."
            ).get_failure_response()
        report = request.data.get("report")
        if not report:
            return CustomResponse(
                general_message="Please provide the report"
            ).get_failure_response()
        attendee_map = {
            attendee.user_id_id: attendee
            for attendee in CircleMeetingAttendees.objects.filter(
                meet_id=circle_meeting, user_id_id__in=attendees.keys()
            )
        }
        for attendee_id, approved in attendees.items():
            attendee = attendee_map.get(attendee_id)
            if not attendee or not attendee.is_joined:
                return CustomResponse(
                    general_message="Attendee has not joined the Circle Meeting"
                ).get_failure_response()
            if not attendee.is_report_submitted:
                return CustomResponse(
                    general_message="Attendee has not submitted the report"
                ).get_failure_response()
        karma_user_ids = []
        to_update = []
        for attendee_id, approved in attendees.items():
            attendee = attendee_map[attendee_id]
            attendee.is_lc_approved = approved
            to_update.append(attendee)
            if approved:
                karma_user_ids.append(attendee_id)
        with transaction.atomic():
            CircleMeetingAttendees.objects.bulk_update(to_update, ["is_lc_approved"])
            circle_meeting.is_report_submitted = True
            circle_meeting.report_text = report
            circle_meeting.save()
            if karma_user_ids:
                add_karma(
                    karma_user_ids,
                    Lc.LC_REPORT_HASHTAG.value,
                    user_id,
                    Lc.LC_REPORT_KARMA.value,
                )
        return CustomResponse(
            general_message="The report has been submitted successfully"
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Delete Learning Circle Report.",
        responses={200: OpenApiResponse(description="Meeting report deleted successfully. No response body.")},
    )
    def delete(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        if circle_meeting.created_by_id != user_id:
            return CustomResponse(
                general_message="You do not have permission to delete the report"
            ).get_failure_response()
        if not circle_meeting.is_report_submitted:
            return CustomResponse(
                general_message="The report has not been submitted"
            ).get_failure_response()
        if circle_meeting.is_approved:
            return CustomResponse(
                general_message="The report has been approved by the Learning Circle organizer"
            ).get_failure_response()
        attendees = CircleMeetingAttendees.objects.filter(
            meet_id=circle_meeting, is_joined=True
        )
        with transaction.atomic():
            # Only the request that withdraws the report removes its karma. A second delete sent
            # meanwhile (a double click) waits on this row, then matches nothing and stops, so it
            # can't remove the awards of earlier meetings.
            withdrawn = CircleMeetingLog.objects.filter(
                id=circle_meeting.id, is_report_submitted=True, is_approved=False
            ).update(
                is_report_submitted=False,
                report_text=None,
                updated_at=DateTimeUtils.get_current_utc_time(),
            )
            if not withdrawn:
                return CustomResponse(
                    general_message="The report has not been submitted"
                ).get_failure_response()
            # Read after the withdrawal, so a submit that committed meanwhile is counted.
            karma_user_ids = list(
                attendees.filter(is_lc_approved=True).values_list("user_id_id", flat=True)
            )
            attendees.update(is_lc_approved=False)
            if karma_user_ids:
                remove_karma(
                    karma_user_ids,
                    Lc.LC_REPORT_HASHTAG.value,
                    Lc.LC_REPORT_KARMA.value,
                    removed_by=user_id,
                )
        return CustomResponse(
            general_message="The report has been deleted successfully"
        ).get_success_response()


class LearningCircleReportExportAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description=(
            "Export a meeting's minutes and every attendee's individual report "
            "as a single CSV file. Accessible to the meeting creator, circle "
            "lead, or circle creator."
        ),
        responses={200: OpenApiResponse(description="CSV file download.")},
    )
    def get(self, request, meet_id):
        user_id = JWTUtils.fetch_user_id(request)
        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
        circle = circle_meeting.circle_id
        if circle_meeting.created_by_id != user_id and not _is_lead_or_creator(
            circle, user_id
        ):
            return CustomResponse(
                general_message="You do not have permission to export the report"
            ).get_failure_response()

        # Materialized once: .count() below and the row-by-row CSV write further
        # down would otherwise each re-execute the same SELECT.
        attendees = list(
            CircleMeetingAttendees.objects.filter(
                meet_id=circle_meeting, is_joined=True
            )
            .select_related("user_id")
            .order_by("user_id__full_name")
        )

        meet_time = circle_meeting.meet_time
        meet_time_str = (
            meet_time.strftime("%Y-%m-%d %H:%M:%S") if meet_time else ""
        )
        safe_title = "".join(
            ch if ch.isalnum() or ch in ("-", "_") else "_"
            for ch in (circle_meeting.title or "meeting")
        ).strip("_") or "meeting"
        filename = f"meeting_report_{safe_title}_{circle_meeting.meet_code or circle_meeting.id}.csv"

        buffer = HttpResponse(content_type="text/csv")

        def clean(value):
            if value is None:
                return ""
            text = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
            if text and text[0] in ("=", "+", "-", "@"):
                text = "'" + text
            return text

        writer = csv.writer(buffer, lineterminator="\n")

        writer.writerow(["Meeting Report"])
        writer.writerow(["Learning Circle", clean(circle.title)])
        writer.writerow(["Interest Group", clean(getattr(circle.ig, "name", ""))])
        writer.writerow(["Meeting Title", clean(circle_meeting.title)])
        writer.writerow(["Description", clean(circle_meeting.description)])
        writer.writerow(["Mode", clean(circle_meeting.mode)])
        writer.writerow(["Meeting Time", clean(meet_time_str)])
        writer.writerow(["Duration (hours)", clean(circle_meeting.duration)])
        writer.writerow(["Place", clean(circle_meeting.meet_place)])
        writer.writerow(["Meet Link", clean(circle_meeting.meet_link)])
        writer.writerow(["Meet Code", clean(circle_meeting.meet_code)])
        writer.writerow(
            ["Report Submitted", "Yes" if circle_meeting.is_report_submitted else "No"]
        )
        writer.writerow(
            ["LC Approved", "Yes" if circle_meeting.is_approved else "No"]
        )
        writer.writerow(["Total Attendees", len(attendees)])
        writer.writerow([])
        writer.writerow(["Minutes of Meeting"])
        writer.writerow([clean(circle_meeting.report_text)])
        writer.writerow([])
        writer.writerow(["Attendee Reports"])
        writer.writerow(
            [
                "MuID",
                "Full Name",
                "Report Submitted",
                "LC Approved",
                "Report",
                "Report Link",
            ]
        )
        for attendee in attendees:
            user = attendee.user_id
            writer.writerow(
                [
                    clean(user.muid),
                    clean(user.full_name),
                    "Yes" if attendee.is_report_submitted else "No",
                    "Yes" if attendee.is_lc_approved else "No",
                    clean(attendee.report_text),
                    clean(attendee.report_link),
                ]
            )

        response = HttpResponse(
            gzip.compress(buffer.content),
            content_type="text/csv",
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Encoding"] = "gzip"
        return response


class LearningCircleMeetingPublicListView(APIView):
    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Learning Circle Meeting Public List.",
        responses={200: CircleMeetupPublicSerializer},
    )
    def get(self, request):
        request_data = request.query_params
        ig_id = request_data.get("ig_id", None)
        queryset = (
            CircleMeetingLog.objects.select_related(
                "circle_id__ig", "circle_id__org", "created_by"
            )
            .all()
            .order_by("-meet_time")
        )
        if ig_id:
            queryset = queryset.filter(circle_id__ig_id=ig_id)

        paginated_queryset = CommonUtils.get_paginated_queryset(
            queryset,
            request,
            search_fields=["title", "description", "circle_id__ig__name"],
        )

        serializer = CircleMeetupPublicSerializer(
            paginated_queryset.get("queryset"), many=True
        )

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )


class LearningCircleMeetingListAPI(APIView):

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Learning Circle Meeting List.",
        responses={200: CircleMeetupMinSerializer},
    )
    def get(self, request):

        request_data = request.query_params
        category = request_data.get("category", None)
        saved = request_data.get("saved", "0")
        participated = request_data.get("participated", "0")
        saved = str(saved).lower() in ("true", "1")
        participated = str(participated).lower() in ("true", "1")
        user_id = None
        if JWTUtils.is_jwt_authenticated(request):
            user_id = JWTUtils.fetch_user_id(request)
        else:
            return CustomResponse(
                general_message="User not authenticated"
            ).get_failure_response(status_code=401)
        if saved or participated:
            category = "all"
        if saved and participated:
            return CustomResponse(
                general_message="Please provide either saved or participated"
            ).get_failure_response()
        if user_id and not category and category != "all":
            # user_id = JWTUtils.fetch_user_id(request)
            category = UserDomains.objects.filter(user_id=user_id).values_list(
                "domain_name", flat=True
            )

        if category != "all" and isinstance(category, str):
            category = [category]
        if saved:
            filter = Q(user_id=user_id, is_joined=False)
        elif participated:
            filter = Q(user_id=user_id, is_joined=True)
        else:
            filter = Q(user_id=user_id, is_report_submitted=False)
        user_meetups = (
            []
            if not user_id
            else CircleMeetingAttendees.objects.filter(filter).values_list(
                "meet_id_id", flat=True
            )
        )
        if saved or participated:
            filter = Q(id__in=user_meetups)
        else:
            filter = Q()
        meetings = (
            CircleMeetingLog.objects.filter(filter)
            .select_related("circle_id__ig", "circle_id__org", "created_by")
            .prefetch_related("circle_meeting_attendance_meet_id")
            .order_by("meet_time")
        )
        if category and category != "all" and isinstance(category, list):
            meetings = meetings.filter(circle_id__ig__category__in=category)

        paginated_queryset = CommonUtils.get_paginated_queryset(
            meetings, request, search_fields=["title"]
        )
        serializer = CircleMeetupMinSerializer(
            paginated_queryset.get("queryset"), many=True, context={"user_id": user_id}
        )

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )




class LearningCircleMemberDetailsView(APIView):
    @extend_schema(tags=['Dashboard - Learningcircle'], description="Retrieve Learning Circle Member Details.",
        responses={200: inline_serializer(
            "LearningCircleMemberDetailsResponse",
            fields={
                "owner": inline_serializer(
                    "LearningCircleMemberDetailsOwner",
                    fields={
                        "id": s.CharField(help_text="UUID of the circle creator"),
                        "full_name": s.CharField(help_text="Full name of the circle creator"),
                        "profile_pic": s.CharField(allow_null=True, help_text="Profile picture URL of the circle creator"),
                        "muid": s.CharField(help_text="Unique mulearn ID of the circle creator"),
                    },
                ),
                "members": s.ListField(
                    child=inline_serializer(
                        "LearningCircleMemberItem",
                        fields={
                            "id": s.CharField(help_text="UUID of the member"),
                            "full_name": s.CharField(help_text="Full name of the member"),
                            "profile_pic": s.CharField(allow_null=True, help_text="Profile picture URL of the member"),
                            "muid": s.CharField(help_text="Unique mulearn ID of the member"),
                            "ig_karma": s.IntegerField(help_text="Total karma earned by the member in this circle's interest group"),
                            "is_leader": s.BooleanField(help_text="Whether this member holds the lead role in the circle"),
                        },
                    ),
                    help_text="Accepted members sorted by ig_karma descending",
                ),
            },
        )},
    )
    def get(self, request, circle_id):
        try:
            circle = LearningCircle.objects.select_related('ig', 'created_by').get(id=circle_id)
            
            member_links = UserCircleLink.objects.filter(
                circle=circle_id,
                accepted=True,
            ).select_related('user')
            
            leaders = set(link.user_id for link in member_links if link.lead)

            member_ids = [link.user_id for link in member_links]

            # member_links.select_related('user') already hydrated each user --
            # User.objects.filter(id__in=member_ids) here would just re-fetch the
            # same rows a second time.
            users = {link.user_id: link.user for link in member_links}

            karma_data = KarmaActivityLog.objects.filter(
                user_id__in=member_ids,
                task__ig=circle.ig
            ).values('user_id').annotate(
                ig_karma=Sum('karma')
            )
            
            karma_by_user = {item['user_id']: item['ig_karma'] for item in karma_data}
            
            member_details = []
          
            for link in member_links:
                user_id = link.user_id
                user = users.get(user_id)
                if not user:
                    continue
                member_details.append({
                    'id': user.id,
                    'full_name': user.full_name,
                    'profile_pic': user.profile_pic,
                    'muid': user.muid,
                    'ig_karma': karma_by_user.get(user.id, 0),
                    'is_leader': user.id in leaders
                })
            
            # Sort by karma (highest first)
            member_details = sorted(member_details, key=lambda x: x['ig_karma'], reverse=True)

            # Build owner details from the current leader, falling back to circle creator
            leader_id = next(iter(leaders), None)
            if leader_id and leader_id in users:
                owner = users[leader_id]
            else:
                owner = circle.created_by
            owner_details = {
                'id': owner.id,
                'full_name': owner.full_name,
                'profile_pic': owner.profile_pic,
                'muid': owner.muid,
            }
            
            return CustomResponse(
                general_message="Learning Circle member details fetched successfully",
                response={
                    'owner': owner_details,
                    'members': member_details,
                }
            ).get_success_response()
        
        except LearningCircle.DoesNotExist:
            return CustomResponse(
                general_message="Learning Circle not found"
            ).get_failure_response()

# --- New Views ---


def _is_lead_or_creator(circle, user_id):
    """Returns True if the user is the circle creator OR has lead=True in UserCircleLink."""
    if circle.created_by_id == user_id:
        return True
    return UserCircleLink.objects.filter(
        circle=circle, user_id=user_id, accepted=True, lead=True
    ).exists()


def _is_member_or_creator(circle, user_id):
    """Returns True if the user is the circle creator OR an accepted member (incl. leads)."""
    if circle.created_by_id == user_id:
        return True
    return UserCircleLink.objects.filter(
        circle=circle, user_id=user_id, accepted=True
    ).exists()


def _get_meeting_or_response(meet_id):
    """Fetch a CircleMeetingLog by id, or return (None, failure_response) when missing.

    Prevents an unhandled DoesNotExist (HTTP 500) when a stale, deleted or
    mistyped meeting link is opened. Usage:

        circle_meeting, error = _get_meeting_or_response(meet_id)
        if error:
            return error
    """
    meeting = CircleMeetingLog.objects.filter(id=meet_id).first()
    if meeting is None:
        return None, CustomResponse(
            general_message="Meeting not found"
        ).get_failure_response()
    return meeting, None


class UserCircleListAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve User Circle List.",
        responses={200: UserCircleListSerializer},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        links = (
            UserCircleLink.objects.filter(user_id=user_id, accepted=True)
            .select_related('circle__ig', 'circle__org')
            .order_by('-accepted_at')
        )
        paginated_queryset = CommonUtils.get_paginated_queryset(
            links, request, search_fields=["circle__title"]
        )
        page = paginated_queryset.get("queryset")
        circle_ids = [link.circle_id for link in page]
        total_members_map = {
            row["circle"]: row["count"]
            for row in UserCircleLink.objects.filter(
                circle_id__in=circle_ids, accepted=True
            ).values("circle").annotate(count=Count("id"))
        }
        from .learningcircle_serializer import UserCircleListSerializer
        serializer = UserCircleListSerializer(
            page, many=True, context={"total_members_map": total_members_map}
        )
        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )


class CircleJoinAPI(APIView):
    """
    POST  — member sends a join request (pending lead approval)
    GET   — lead/creator lists all pending join requests
    PATCH — lead/creator accepts or rejects a pending join request
    """
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Circle Join.",
        responses={200: CircleJoinRequestSerializer},
    )
    def post(self, request, circle_id: str):
        """User sends a join request. Creates a pending UserCircleLink (accepted=None)."""
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if circle.created_by_id == user_id:
            return CustomResponse(
                general_message="You are the creator of this circle"
            ).get_failure_response()

        existing = UserCircleLink.objects.filter(circle=circle, user_id=user_id).first()

        if existing:
            if existing.accepted is True:
                return CustomResponse(
                    general_message="You are already a member of this circle"
                ).get_failure_response()
            # Accept a pending invite sent by a lead
            if existing.is_invited and existing.accepted is None:
                existing.accepted = True
                existing.accepted_at = DateTimeUtils.get_current_utc_time()
                existing.save()
                return CustomResponse(
                    general_message="Invitation accepted. You have joined the circle."
                ).get_success_response()
            # A pending join request already exists
            if not existing.is_invited and existing.accepted is None:
                return CustomResponse(
                    general_message="Join request already sent. Waiting for lead approval."
                ).get_failure_response()
            # Any other link state (e.g. previously rejected)
            return CustomResponse(
                general_message="You have a previous link to this circle that prevents joining. Contact the circle lead."
            ).get_failure_response()

        requester_name = User.objects.filter(id=user_id).values_list("full_name", flat=True).first() or ""

        # Pre-generate the link ID so we can use it as the occurrence discriminator
        # in the dedupe_key. This ensures that if two different users each request to
        # join the same LC, the lead gets a separate notification for each one.
        link_id = str(uuid.uuid4())

        with transaction.atomic():
            UserCircleLink.objects.create(
                id=link_id,
                user_id=user_id,
                circle=circle,
                lead=False,
                is_invited=False,
                accepted=None,
                accepted_at=None,
            )
            NotificationService.dispatch(
                notif_type = NotificationType.LC_JOIN_REQUEST,
                audience   = Audience.lc_lead(circle_id),
                context    = {"lc_name": circle.title, "requester_name": requester_name},
                entity_id  = str(circle_id),
                occurrence = link_id,   # unique per request — prevents cross-user deduplication
                actor_id   = user_id,
            )

        return CustomResponse(
            general_message="Join request sent. Waiting for lead approval."
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Circle Join.",
        responses={200: CircleJoinRequestSerializer},
    )
    def get(self, request, circle_id: str):
        """Lead/creator lists all pending join requests for this circle."""
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can view join requests"
            ).get_failure_response()

        pending = UserCircleLink.objects.filter(
            circle=circle, is_invited=False, accepted__isnull=True
        ).select_related('user')

        from .learningcircle_serializer import CircleJoinRequestSerializer
        serializer = CircleJoinRequestSerializer(pending, many=True)
        return CustomResponse(
            general_message="Pending join requests fetched successfully",
            response=serializer.data,
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Partially update Circle Join.",
        responses={200: CircleJoinRequestSerializer},
    )
    def patch(self, request, circle_id: str):
        """Lead/creator accepts or rejects a pending join request. Body: {link_id, action: accept|reject}"""
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can manage join requests"
            ).get_failure_response()

        link_id = request.data.get("link_id")
        if not link_id:
            return CustomResponse(general_message="link_id is required").get_failure_response()

        try:
            link = UserCircleLink.objects.get(
                id=link_id, circle=circle, accepted__isnull=True
            )
        except UserCircleLink.DoesNotExist:
            return CustomResponse(
                general_message="Pending request not found"
            ).get_failure_response()

        action = request.data.get("action")
        if action not in ("accept", "reject"):
            return CustomResponse(
                general_message="Invalid action. Must be 'accept' or 'reject'"
            ).get_failure_response()

        if action == "accept":
            with transaction.atomic():
                link.accepted = True
                link.accepted_at = DateTimeUtils.get_current_utc_time()
                link.save()
                NotificationService.dispatch(
                    notif_type = NotificationType.LC_JOIN_APPROVED,
                    audience   = Audience.user(str(link.user_id)),
                    context    = {"lc_name": circle.title},
                    entity_id  = str(circle_id),
                    occurrence = str(link.id),   # unique per join request instance
                    actor_id   = user_id,
                )
            return CustomResponse(
                general_message="Join request accepted. User is now a member."
            ).get_success_response()

        with transaction.atomic():
            link.accepted = False
            link.save()
            NotificationService.dispatch(
                notif_type = NotificationType.LC_JOIN_REJECTED,
                audience   = Audience.user(str(link.user_id)),
                context    = {"lc_name": circle.title},
                entity_id  = str(circle_id),
                occurrence = str(link.id),   # unique per join request instance
                actor_id   = user_id,
            )
        return CustomResponse(
            general_message="Join request rejected."
        ).get_success_response()


class CircleMemberAddAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Circle Member Add.",
        responses={200: OpenApiResponse(description="Member added to the circle successfully. No response body.")},
    )
    def post(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can add members"
            ).get_failure_response()

        target_muid = request.data.get("muid")
        if not target_muid:
            return CustomResponse(general_message="muid is required").get_failure_response()

        try:
            target_user = User.objects.get(muid=target_muid)
        except User.DoesNotExist:
            return CustomResponse(general_message="No user found with this muid").get_failure_response()

        target_user_id = target_user.id

        already_member = UserCircleLink.objects.filter(
            circle=circle, user_id=target_user_id, accepted=True
        ).exists()
        if already_member:
            return CustomResponse(
                general_message="User is already a member of this circle"
            ).get_failure_response()

        with transaction.atomic():
            # Remove any pending invite if exists to avoid duplicate. Atomic with
            # the create below so a failure after the delete can't leave the
            # target with neither a pending invite nor a membership.
            UserCircleLink.objects.filter(
                circle=circle, user_id=target_user_id, accepted__isnull=True
            ).delete()

            UserCircleLink.objects.create(
                id=str(uuid.uuid4()),
                user_id=target_user_id,
                circle=circle,
                lead=False,
                is_invited=False,
                accepted=True,
                accepted_at=DateTimeUtils.get_current_utc_time(),
            )
        return CustomResponse(general_message="Member added successfully").get_success_response()


class CircleInviteAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Create Circle Invite.",
        request=CircleInviteSerializer,
        responses={200: CircleInviteSerializer},
    )
    def post(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can send invitations"
            ).get_failure_response()

        from .learningcircle_serializer import CircleInviteSerializer
        serializer = CircleInviteSerializer(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(
                general_message="Invalid data", response=serializer.errors
            ).get_failure_response()

        target_user_id = serializer.validated_data['user_id']
        invite_as_lead = serializer.validated_data.get('lead', False)

        # Check already a member
        already_member = UserCircleLink.objects.filter(
            circle=circle, user_id=target_user_id, accepted=True
        ).exists()
        if already_member:
            return CustomResponse(
                general_message="User is already a member of this circle"
            ).get_failure_response()

        # Check pending invite already exists
        pending_invite = UserCircleLink.objects.filter(
            circle=circle, user_id=target_user_id, is_invited=True, accepted__isnull=True
        ).exists()
        if pending_invite:
            return CustomResponse(
                general_message="An invitation is already pending for this user"
            ).get_failure_response()

        link_id = str(uuid.uuid4())
        with transaction.atomic():
            UserCircleLink.objects.create(
                id=link_id,
                user_id=target_user_id,
                circle=circle,
                lead=invite_as_lead,
                is_invited=True,
                invited_by_id=user_id,
                accepted=None,
            )
            NotificationService.dispatch(
                notif_type = NotificationType.LC_INVITE,
                audience   = Audience.user(str(target_user_id)),
                context    = {"lc_name": circle.title},
                entity_id  = str(circle_id),
                occurrence = link_id,   # unique per invite — allows re-invite after decline
                actor_id   = user_id,
            )
        return CustomResponse(general_message="Invitation sent successfully").get_success_response()


class CircleInviteStatusAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Circle Invite Status.",
        responses={200: CircleInviteStatusSerializer},
    )
    def get(self, request):
        """List all pending invitations for the current user."""
        user_id = JWTUtils.fetch_user_id(request)
        pending = UserCircleLink.objects.filter(
            user_id=user_id, is_invited=True, accepted__isnull=True
        ).select_related('circle__ig', 'invited_by')
        from .learningcircle_serializer import CircleInviteStatusSerializer
        serializer = CircleInviteStatusSerializer(pending, many=True)
        return CustomResponse(
            general_message="Invitations fetched successfully",
            response=serializer.data,
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Circle Invite Status.",
        responses={200: CircleInviteStatusSerializer},
    )
    def post(self, request, link_id: str = None):
        """Accept or reject an invitation by its link_id."""
        user_id = JWTUtils.fetch_user_id(request)

        if link_id is None:
            link_id = request.data.get('link_id')
        
        if not link_id:
            return CustomResponse(
                general_message="link_id is required"
            ).get_failure_response()


        try:
            link = UserCircleLink.objects.get(id=link_id, user_id=user_id, is_invited=True)
        except UserCircleLink.DoesNotExist:
            return CustomResponse(
                general_message="Invitation not found"
            ).get_failure_response()

        if link.accepted is not None:
            return CustomResponse(
                general_message="This invitation has already been responded to"
            ).get_failure_response()

        action = request.data.get("action")
        if action not in ("accept", "reject"):
            return CustomResponse(
                general_message="Invalid action. Must be 'accept' or 'reject'"
            ).get_failure_response()

        if action == "accept":
            link.accepted = True
            link.accepted_at = DateTimeUtils.get_current_utc_time()
            link.save()
            return CustomResponse(
                general_message="Invitation accepted successfully"
            ).get_success_response()

        link.accepted = False
        link.save()
        return CustomResponse(
            general_message="Invitation rejected successfully"
        ).get_success_response()


class CircleSentInvitesAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Retrieve Circle Sent Invites.",
        responses={200: CircleSentInvitesSerializer},
    )
    def get(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can view sent invitations"
            ).get_failure_response()

        # Optional status filter: pending | accepted | rejected
        status_filter = request.query_params.get("status", None)
        qs = UserCircleLink.objects.filter(circle=circle, is_invited=True).select_related('user')

        if status_filter == "pending":
            qs = qs.filter(accepted__isnull=True)
        elif status_filter == "accepted":
            qs = qs.filter(accepted=True)
        elif status_filter == "rejected":
            qs = qs.filter(accepted=False)

        from .learningcircle_serializer import CircleSentInvitesSerializer
        serializer = CircleSentInvitesSerializer(qs, many=True)
        return CustomResponse(
            general_message="Sent invitations fetched successfully",
            response=serializer.data,
        ).get_success_response()


class CircleTransferLeadAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Learningcircle'], description="Create Circle Transfer Lead.",
        responses={200: OpenApiResponse(description="Circle lead transferred successfully. No response body.")},
    )
    def post(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can transfer leadership"
            ).get_failure_response()

        target_muid = request.data.get("muid")
        if not target_muid:
            return CustomResponse(general_message="muid is required").get_failure_response()

        try:
            target_user = User.objects.get(muid=target_muid)
        except User.DoesNotExist:
            return CustomResponse(general_message="No user found with this muid").get_failure_response()

        target_user_id = target_user.id

        if target_user_id == user_id:
            return CustomResponse(
                general_message="You are already the lead"
            ).get_failure_response()

        with transaction.atomic():
            # Lock ALL lead links in this circle to serialize concurrent transfers.
            # This prevents two creator-authorized transfers from both promoting
            # different targets, which would leave the circle with multiple leads.
            current_leads = list(
                UserCircleLink.objects.select_for_update().filter(
                    circle=circle, accepted=True, lead=True
                )
            )

            target_link = UserCircleLink.objects.select_for_update().filter(
                circle=circle, user_id=target_user_id, accepted=True
            ).first()

            if not target_link:
                return CustomResponse(
                    general_message="Target user is not an accepted member of this circle"
                ).get_failure_response()

            if target_link.lead:
                return CustomResponse(
                    general_message="Target user is already the lead"
                ).get_failure_response()

            # Re-validate requester authority inside the transaction
            is_creator = (circle.created_by_id == user_id)
            caller_link = next((l for l in current_leads if l.user_id == user_id), None)
            if not is_creator and not caller_link:
                return CustomResponse(
                    general_message="Only the circle lead or creator can transfer leadership"
                ).get_failure_response()

            # Demote all existing leads (should be at most one, but defensive)
            for lead_link in current_leads:
                lead_link.lead = False
                lead_link.save()

            target_link.lead = True
            target_link.save()

        return CustomResponse(
            general_message="Lead transferred successfully"
        ).get_success_response()


class CircleLeaveAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Leave a Learning Circle. Leads must transfer leadership first.",
        responses={200: OpenApiResponse(description="Left the circle successfully. No response body.")},
    )
    def delete(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if circle.created_by_id == user_id:
            return CustomResponse(
                general_message="The circle creator cannot leave. Delete the circle instead."
            ).get_failure_response()

        with transaction.atomic():
            link = UserCircleLink.objects.select_for_update().filter(
                circle=circle, user_id=user_id, accepted=True
            ).first()

            if not link:
                return CustomResponse(
                    general_message="You are not a member of this circle"
                ).get_failure_response()

            if link.lead:
                return CustomResponse(
                    general_message="You are the lead. Transfer leadership before leaving."
                ).get_failure_response()

            left_link_id = str(link.id)
            link.delete()

            leaver_name = User.objects.filter(id=user_id).values_list("full_name", flat=True).first() or ""
            NotificationService.dispatch(
                notif_type = NotificationType.LC_MEMBER_LEFT,
                audience   = Audience.lc_lead(circle_id),
                context    = {"lc_name": circle.title, "member_name": leaver_name},
                entity_id  = str(circle_id),
                occurrence = left_link_id,   # unique per leave — the deleted link's own id
                actor_id   = user_id,
            )

        return CustomResponse(
            general_message="You have left the circle successfully"
        ).get_success_response()


class CircleMemberRemoveAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Learningcircle'],
        description="Remove (kick) a member from a Learning Circle. Only the lead or creator can do this.",
        responses={200: OpenApiResponse(description="Member removed from the circle successfully. No response body.")},
    )
    def delete(self, request, circle_id: str):
        user_id = JWTUtils.fetch_user_id(request)

        try:
            circle = LearningCircle.objects.get(id=circle_id)
        except LearningCircle.DoesNotExist:
            return CustomResponse(general_message="Learning Circle not found").get_failure_response()

        if not _is_lead_or_creator(circle, user_id):
            return CustomResponse(
                general_message="Only the circle lead or creator can remove members"
            ).get_failure_response()

        target_muid = request.data.get("muid")
        if not target_muid:
            return CustomResponse(general_message="muid is required").get_failure_response()

        try:
            target_user = User.objects.get(muid=target_muid)
        except User.DoesNotExist:
            return CustomResponse(general_message="No user found with this muid").get_failure_response()

        target_user_id = target_user.id

        if target_user_id == user_id:
            return CustomResponse(
                general_message="You cannot remove yourself. Use the leave endpoint instead."
            ).get_failure_response()

        if target_user_id == circle.created_by_id:
            return CustomResponse(
                general_message="The circle creator cannot be removed"
            ).get_failure_response()

        with transaction.atomic():
            # Lock both the requester's and target's links to prevent
            # a concurrent leadership transfer from racing with removal
            requester_link = UserCircleLink.objects.select_for_update().filter(
                circle=circle, user_id=user_id, accepted=True
            ).first()

            # Re-validate requester authority inside the transaction
            is_creator = (circle.created_by_id == user_id)
            if not is_creator and (not requester_link or not requester_link.lead):
                return CustomResponse(
                    general_message="Only the circle lead or creator can remove members"
                ).get_failure_response()

            link = UserCircleLink.objects.select_for_update().filter(
                circle=circle, user_id=target_user_id, accepted=True
            ).first()

            if not link:
                return CustomResponse(
                    general_message="User is not a member of this circle"
                ).get_failure_response()

            if link.lead:
                return CustomResponse(
                    general_message="Transfer leadership before removing the circle lead"
                ).get_failure_response()

            removed_link_id = str(link.id)
            link.delete()

            NotificationService.dispatch(
                notif_type = NotificationType.LC_MEMBER_REMOVED,
                audience   = Audience.user(str(target_user_id)),
                context    = {"lc_name": circle.title},
                entity_id  = str(circle_id),
                occurrence = removed_link_id,   # unique per removal — the deleted link's own id
                actor_id   = user_id,
            )

        return CustomResponse(
            general_message="Member removed successfully"
        ).get_success_response()
