"""The base views every new endpoint builds on (issue 0026, docs/architecture/04-module-rules.md#authorization).

- **MuLearnAPIView** is authenticated by default: a caller without a valid token gets the token failure
  old clients refresh on. ``self.ok(data, status=200)`` returns the success envelope. Errors are raised,
  never built by hand: the exception handler renders them (building_blocks/api/exceptions.py).
- **PublicAPIView** is the only way to let anonymous callers in. It states a ``public_reason`` and is
  listed in tests/architecture/allowlists/public_views.txt. A view without a reason fails at import.

Throttling, renderers and parsers come from the project's REST_FRAMEWORK settings. Neither view
paginates: list endpoints add keyset pagination (docs/architecture/07-api-standards.md).
"""

from django.core.exceptions import ImproperlyConfigured
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from building_blocks.api.authentication import RequireToken, TokenAuthentication
from building_blocks.observability.context import current_request_id


class MuLearnAPIView(APIView):
    """An endpoint for signed-in callers. ``request.user`` is a TokenUser with the caller's ``user_id``.

    A view may add permission classes, keeping RequireToken first, but it can't drop authentication:
    an empty ``permission_classes`` or AllowAny fails at import. Use PublicAPIView instead.
    """

    # Set here, not taken from the project defaults, which still allow anyone (ADR-007, Phase 5).
    authentication_classes = (TokenAuthentication,)
    permission_classes = (RequireToken,)

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        cls._check_access_rule()

    @classmethod
    def _check_access_rule(cls):
        permissions = list(cls.permission_classes)
        if not permissions or AllowAny in permissions:
            raise ImproperlyConfigured(
                f"{cls.__qualname__} lets anyone in through permission_classes. "
                "Subclass PublicAPIView and set public_reason instead."
            )

    def ok(self, data=None, status: int = 200) -> Response:
        """The success envelope, with ``data`` as its ``response``."""
        if not 200 <= status < 300 or status == 204:
            raise ValueError(f"ok() sends a success with a body: status {status} isn't one.")
        return Response(
            {
                "hasError": False,
                "statusCode": status,
                "code": "ok",
                "message": {"general": [], "fields": {}},
                "response": {} if data is None else data,
                "requestId": current_request_id(),
            },
            status=status,
        )


class PublicAPIView(MuLearnAPIView):
    """An endpoint anyone may call. Each subclass sets ``public_reason`` itself and is in the allowlist.

    A valid token is still read, so ``request.user`` is a TokenUser when the caller sent one; a token
    that is present but invalid is refused (building_blocks/api/authentication.py).
    """

    permission_classes = (AllowAny,)
    public_reason: str

    @classmethod
    def _check_access_rule(cls):
        if cls.__module__ == __name__ and cls.__qualname__ == "PublicAPIView":
            return  # the base itself, being defined: the name isn't bound yet
        # Its own, not inherited: every public endpoint says why it is public.
        reason = cls.__dict__.get("public_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ImproperlyConfigured(
                f"{cls.__qualname__} is a PublicAPIView, so it must set public_reason: why anyone may call it."
            )
