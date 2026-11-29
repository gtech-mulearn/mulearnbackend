"""Who is calling: the token authentication behind MuLearnAPIView (issue 0026).

The token check itself isn't here. ``settings.API_TOKEN_VALIDATOR`` names a function
``validate(request) -> user_id`` that returns the caller's user id or raises the token failure old
clients refresh on (401 or 403 with ``statusCode 1000``, docs/architecture/07-api-standards.md). Today it
names the legacy check, through the adapter in utils/token_validation.py, so new views fail a token
exactly as legacy views do. building_blocks never imports legacy code, so the function is named in
settings rather than imported. When token validation moves here, only the setting changes.

The caller is a ``TokenUser``: a user id and nothing else. Authorization never reads the token's
claims; it reads verified grants (ADR-007, docs/architecture/08-auth-and-permissions.md).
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
    """The signed-in caller of a MuLearnAPIView, as ``request.user``."""

    user_id: str
    is_authenticated = True
    is_anonymous = False

    @property
    def pk(self) -> str:
        # DRF's per-user throttles key on request.user.pk.
        return self.user_id


@lru_cache(maxsize=4)
def _load(path: str):
    return import_string(path)


def validate_token(request) -> str:
    """The caller's user id, or the configured validator's token failure. Fails closed if unset."""
    path = getattr(settings, VALIDATOR_SETTING, None)
    if not path:
        raise ImproperlyConfigured(f"settings.{VALIDATOR_SETTING} must name the token validator function.")
    return _load(path)(request)


class TokenAuthentication(BaseAuthentication):
    """A request without an Authorization header is anonymous; one with a header must carry a valid token.

    A present but invalid token is refused even on a public view, as utils.permission's
    OptionalAuthentication does, so the client refreshes it instead of silently browsing signed out.
    """

    def authenticate(self, request):
        if not get_authorization_header(request):
            return None
        user_id = validate_token(request)
        if not user_id:
            raise exceptions.AuthenticationFailed()
        bind_user_id(str(user_id))
        return TokenUser(user_id=str(user_id)), None

    def authenticate_header(self, request):
        return 'Bearer realm="api"'


class RequireToken(BasePermission):
    """Signed-in callers only. An anonymous caller gets the validator's own token failure."""

    def has_permission(self, request, view):
        if request.user and request.user.is_authenticated:
            return True
        # Not authenticated: let the validator raise its failure (for a missing header, the legacy
        # "Invalid token header" one). Should it accept the request anyway, it is still refused.
        validate_token(request)
        return False
