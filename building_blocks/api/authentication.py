"""Who is calling: the token authentication behind MuLearnAPIView (issue 0026).

The token check itself isn't here. ``settings.API_TOKEN_VALIDATOR`` names a function
``validate(request) -> user_id`` that returns the caller's user id or raises the token failure old
clients refresh on (401 or 403 with ``statusCode 1000``, docs/architecture/07-api-standards.md). Today it
names the legacy check, through the adapter in utils/token_validation.py, so new views fail a token
exactly as legacy views do. building_blocks never imports legacy code, so the function is named in
settings rather than imported. When token validation moves here, only the setting changes. A system
check (building_blocks/api/checks.py) fails startup when the setting doesn't name a function.

The caller is a ``TokenUser``: a user id and nothing else. Authorization never reads the token's
claims; it reads verified grants (ADR-007, docs/architecture/08-auth-and-permissions.md).

Changes to this file need two reviewers (scripts/two_reviewers.py).
"""

from dataclasses import dataclass
from functools import lru_cache

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.permissions import BasePermission

from building_blocks.observability.context import bind_user_id

VALIDATOR_SETTING = "API_TOKEN_VALIDATOR"


@dataclass(frozen=True)
class TokenUser:
    """The signed-in caller of a MuLearnAPIView, as ``request.user``.

    It answers the attributes DRF's permissions read; it is never staff or a superuser, because access
    comes from verified grants, not from flags on the caller.
    """

    user_id: str
    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False

    @property
    def pk(self) -> str:
        # DRF's per-user throttles key on request.user.pk.
        return self.user_id


class TokenFailure(exceptions.ValidationError):
    """A token failure in the legacy shape: 403 with ``statusCode 1000``, which old clients refresh on.

    A ValidationError with a status other than 400, as utils.exception.UnauthorizedAccessException is,
    so the exception handler passes it through unchanged for every view.
    """

    status_code = 403

    def __init__(self, message: str):
        self.detail = {"hasError": True, "message": {"general": [message]}, "statusCode": 1000}


@lru_cache(maxsize=4)
def load_validator(path: str):
    return import_string(path)


def validate_token(request) -> str:
    """The caller's user id, or the configured validator's token failure. Fails closed if unset."""
    path = getattr(settings, VALIDATOR_SETTING, None)
    if not path:
        raise ImproperlyConfigured(f"settings.{VALIDATOR_SETTING} must name the token validator function.")
    user_id = load_validator(path)(request)
    if not user_id:
        # The legacy check's own message for a token without a user id.
        raise TokenFailure("Token Expired or Invalid")
    return str(user_id)


class TokenAuthentication(BaseAuthentication):
    """A request without an Authorization header is anonymous; one with a header must carry a valid token.

    A present but invalid token is refused even on a public view, as utils.permission's
    OptionalAuthentication does, so the client refreshes it instead of silently browsing signed out.
    """

    def authenticate(self, request):
        if not get_authorization_header(request):
            return None
        user_id = validate_token(request)
        bind_user_id(user_id)
        return TokenUser(user_id=user_id), None

    def authenticate_header(self, request):
        return 'Bearer realm="api"'


class RequireToken(BasePermission):
    """Token callers only. Anyone else gets the validator's own token failure.

    Only a TokenUser passes: a user another authenticator put on the request (a Django session or basic
    authentication user) is not a token caller.
    """

    def has_permission(self, request, view):
        if isinstance(request.user, TokenUser):
            return True
        # Let the validator raise its failure (for a missing header, the legacy "Invalid token header"
        # one). Should it accept the request anyway, the request is still refused.
        validate_token(request)
        return False
