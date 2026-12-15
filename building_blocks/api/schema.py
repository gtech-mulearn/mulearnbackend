"""What the OpenAPI schema says about internal views (drf-spectacular).

- **ServiceAuthenticationScheme** documents ``Authorization: Service <name>:<secret>`` as the
  ``serviceAuth`` scheme. It registers itself when this module is imported; building_blocks'
  AppConfig.ready() imports it.
- **InternalAutoSchema**, an InternalAPIView's schema, lists that scheme alone: the project's
  SECURITY setting adds the token scheme to every operation, and an internal view refuses a token.
- **ACT_AS_PARAMETER** and **DRY_RUN_PARAMETER** are the two headers an internal call may send
  (service_authentication.py, dry_run.py). A view lists them in its ``@extend_schema(parameters=...)``.
"""

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.openapi import AutoSchema
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter

from building_blocks.api.dry_run import DRY_RUN_HEADER
from building_blocks.api.service_authentication import ACT_AS_HEADER

SERVICE_SCHEME = "serviceAuth"


class ServiceAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = "building_blocks.api.service_authentication.ServiceAuthentication"
    name = SERVICE_SCHEME

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "Authorization",
            "description": 'A service client: **"Service <name>:<secret>"** (docs/runbooks/service-clients.md).',
        }


class InternalAutoSchema(AutoSchema):
    def get_auth(self):
        super().get_auth()  # registers the serviceAuth component
        return [{SERVICE_SCHEME: []}]


ACT_AS_PARAMETER = OpenApiParameter(
    ACT_AS_HEADER,
    OpenApiTypes.STR,
    OpenApiParameter.HEADER,
    required=True,
    description="The Discord id of the member the client acts for. The client needs the discord_member capability.",
)

DRY_RUN_PARAMETER = OpenApiParameter(
    DRY_RUN_HEADER,
    OpenApiTypes.STR,
    OpenApiParameter.HEADER,
    enum=["true", "false"],
    description="true runs the call and rolls it back: nothing is written, and the answer is the one the "
    "real call would give, with X-Dry-Run: true.",
)
