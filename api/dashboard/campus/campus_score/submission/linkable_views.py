"""Dropdown data for the submission form: records the lead can link, with
values to prefill the form. Each list leaves out records an active submission
already claims; submit checks the same rules again under a lock."""
import pytz
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.views import APIView

from api.dashboard.campus.dash_campus_helper import get_campus_context
from db.campus_submission import CampusProgram
from db.events import Event
from utils.permission import CustomizePermission, role_required
from utils.response import CustomResponse
from utils.utils import CommonUtils

from .. import queries
from ..permissions import CAMPUS_LEAD_ROLES

TAGS = ["Dashboard - Campus Score"]
IST = pytz.timezone("Asia/Kolkata")
PAGE_PARAMS = [
    OpenApiParameter("search", str, description="Matches title"),
    OpenApiParameter("pageIndex", int),
    OpenApiParameter("perPage", int),
]
# Hybrid events had people in the room, so they count as offline.
EVENT_MODE = {
    Event.VenueType.ONLINE: CampusProgram.Mode.ONLINE,
    Event.VenueType.PHYSICAL: CampusProgram.Mode.OFFLINE,
    Event.VenueType.HYBRID: CampusProgram.Mode.OFFLINE,
}


def _ist_date(value):
    return value.astimezone(IST).date() if value else None


class CampusCvpOpenTasksAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "CVP tasks your campus can still submit for: ACTIVE, not past the end date, and "
            "your campus has no submission for it, drafts and rejected ones included (revoked "
            "ones don't count). Every task is open to every campus."
        ),
    )
    def get(self, request):
        org, error = get_campus_context(request)
        if error:
            return error
        data = [
            {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "deliverables": task.deliverables,
                "start_date": task.start_date,
                "end_date": task.end_date,
            }
            for task in queries.open_cvp_tasks(org)
        ]
        return CustomResponse(response={"data": data}).get_success_response()


class LinkableCircleMeetingsAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Past meetings of your campus's learning circles with a submitted report and not "
            "claimed by another submission, with values to prefill an LC_SESSION submission."
        ),
        parameters=PAGE_PARAMS,
    )
    def get(self, request):
        org, error = get_campus_context(request)
        if error:
            return error
        paginated = CommonUtils.get_paginated_queryset(queries.unclaimed_meetings(org), request, ["title"])
        data = []
        for meeting in paginated["queryset"]:
            circle = meeting.circle_id
            meet_date = _ist_date(meeting.meet_time)
            data.append({
                "id": meeting.id,
                "title": meeting.title,
                "meet_time": meeting.meet_time,
                "circle": {"id": circle.id, "title": circle.title},
                # Same keys as the create / edit request.
                "prefill": {
                    "description": (meeting.report_text or "")[:500] or None,
                    "details": {
                        "program_type": CampusProgram.ProgramType.LC_SESSION,
                        "circle_meeting_id": meeting.id,
                        "ig_id": circle.ig_id,
                        "topic": meeting.title[:200],
                        "start_date": meet_date,
                        "end_date": meet_date,
                        "mode": (meeting.mode or "").upper() or None,
                        "participant_count": meeting.attendee_count or None,
                    },
                },
            })
        return CustomResponse().paginated_response(data=data, pagination=paginated["pagination"])


class LinkableEventsAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required(CAMPUS_LEAD_ROLES)
    @extend_schema(
        tags=TAGS,
        description=(
            "Finished events organised by or for your campus (completed, or published / ongoing "
            "with the end date passed) and not claimed by another submission, with values to "
            "prefill a WORKSHOP submission."
        ),
        parameters=PAGE_PARAMS,
    )
    def get(self, request):
        org, error = get_campus_context(request)
        if error:
            return error
        paginated = CommonUtils.get_paginated_queryset(queries.unclaimed_events(org), request, ["title"])
        data = [
            {
                "id": event.id,
                "title": event.title,
                "event_type": event.event_type,
                "status": event.status,
                "start_datetime": event.start_datetime,
                "end_datetime": event.end_datetime,
                # Same keys as the create / edit request.
                "prefill": {
                    "description": (event.description or "")[:500] or None,
                    "details": {
                        "program_type": CampusProgram.ProgramType.WORKSHOP,
                        "event_id": event.id,
                        "ig_id": event.organiser_ig_id or event.scope_ig_id,
                        "topic": event.title[:200],
                        "start_date": _ist_date(event.start_datetime),
                        "end_date": _ist_date(event.end_datetime),
                        "mode": EVENT_MODE.get(event.venue_type),
                    },
                },
            }
            for event in paginated["queryset"]
        ]
        return CustomResponse().paginated_response(data=data, pagination=paginated["pagination"])
