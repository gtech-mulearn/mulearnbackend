"""The internal integrations API (issue 0101, docs/architecture/modules/integrations.md#heartbeat).

A service client holding ``integrations.heartbeat`` reports, about once a minute, how much work it
finished and how much it saw. It speaks for itself, never for a member: it sends no
X-Act-As-Discord-Id (a client without the act-as capability that sends one gets a 403). The view
parses the body, calls one service and answers with what it recorded. A dry run (X-Dry-Run: true)
is checked and answered but records nothing.
"""

from drf_spectacular.utils import OpenApiResponse, extend_schema

from building_blocks.api import InternalAPIView
from building_blocks.api.dry_run import is_dry_run
from modules.integrations.api import serializers as shapes
from modules.integrations.services.heartbeat import record_heartbeat

SCOPE = "integrations.heartbeat"
TAG = "Internal"


class HeartbeatView(InternalAPIView):
    required_scope = SCOPE

    @extend_schema(
        tags=[TAG],
        summary="Report a service client's heartbeat: the events it finished and the messages it saw.",
        request=shapes.HeartbeatRequest,
        responses={
            200: shapes.HeartbeatResponse,
            400: OpenApiResponse(description="A count below 0 or above the limit, or a window outside 1-3600 s."),
            401: OpenApiResponse(description="Not a service client."),
            403: OpenApiResponse(description="The client lacks the scope."),
        },
    )
    def post(self, request):
        serializer = shapes.HeartbeatRequest(data=request.data)
        serializer.is_valid(raise_exception=True)
        body = serializer.validated_data
        beat = record_heartbeat(
            request.user.name,
            body["processed"],
            body["channel_activity"],
            body["window_seconds"],
            dry_run=is_dry_run(request),
        )
        return self.ok(shapes.heartbeat_body(beat))
