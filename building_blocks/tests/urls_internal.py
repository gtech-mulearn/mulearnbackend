"""A URLconf with one internal view under /api/v1/internal/, for building_blocks/tests/mysql/test_service_clients.py."""

from django.urls import path

from building_blocks.api import InternalAPIView
from building_blocks.observability.context import current_user_id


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


urlpatterns = [path("api/v1/internal/probe/", Probe.as_view())]
