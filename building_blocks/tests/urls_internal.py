"""A URLconf with internal views under /api/v1/internal/, for building_blocks/tests/mysql/test_service_clients.py."""

from dataclasses import dataclass

from django.urls import path

from building_blocks.api import InternalAPIView
from building_blocks.api.service_authentication import ActsForMember, RequireService
from building_blocks.messaging import outbox
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.observability.context import current_user_id
from building_blocks.persistence.command import command


class Probe(InternalAPIView):
    required_scope = "probe.read"

    def get(self, request):
        principal = request.principal
        return self.ok(
            {
                "userId": principal.user_id,
                "clientId": principal.client_id,
                "roles": sorted(grant.role for grant in principal.grants),
                "boundUserId": current_user_id(),
            }
        )


@dataclass(frozen=True)
class Written(IntegrationEvent):
    EVENT_TYPE = "internal_probe.written"
    VERSION = 1
    PRODUCER = "internal_probe"


@command("building_blocks")
def write_event() -> str:
    event = Written(aggregate_type="probe", aggregate_id="probe")
    outbox.publish(event)
    return event.event_id


class Writer(InternalAPIView):
    """Writes one outbox event: what a dry run must roll back."""

    required_scope = "probe.write"

    def post(self, request):
        return self.ok({"eventId": write_event()}, status=201)


class ForAMember(InternalAPIView):
    required_scope = "probe.read"
    permission_classes = (RequireService, ActsForMember)

    def get(self, request):
        return self.ok({"userId": request.principal.user_id})


urlpatterns = [
    path("api/v1/internal/probe/", Probe.as_view()),
    path("api/v1/internal/probe/write/", Writer.as_view()),
    path("api/v1/internal/probe/member/", ForAMember.as_view()),
]
