"""Closed by default (security audit P1.2 / R1).

REST_FRAMEWORK uses DefaultJWTAuthentication and RequireLogin for every view
that does not set its own classes, so a view nobody remembered to protect is
closed, not open. Public views carry @public_endpoint
(utils/public_endpoint.py).

SECURITY_DEFAULT_AUTH_MODE: "log" (the default) lets a refused request through
and logs auth_default_would_deny, to find public pages that still need the
label before blocking; "enforce" refuses it.

This module is loaded by DRF's settings while rest_framework.views itself is
still importing, before the apps are ready. So it imports only the DRF base
classes at the top; utils.permission (models, rest_framework.views through
utils.exception) is imported when a request runs.
"""
import logging

import jwt
from django.conf import settings
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.permissions import BasePermission

security_log = logging.getLogger("security")

DEFAULT_AUTH_MODES = ("log", "enforce")
_warned_bad_mode = set()


def default_auth_mode() -> str:
    mode = str(getattr(settings, "SECURITY_DEFAULT_AUTH_MODE", "log") or "log").strip().lower()
    if mode in DEFAULT_AUTH_MODES:
        return mode
    if mode not in _warned_bad_mode:  # an unknown value fails closed
        _warned_bad_mode.add(mode)
        security_log.warning("SECURITY_DEFAULT_AUTH_MODE=%r is unknown: enforcing", mode)
    return "enforce"


def _looks_like_launchpad_token(raw_header) -> bool:
    """Only to stay quiet: Launchpad tokens are refused by the main check
    anyway. The signature is not checked here, so this never lets anything in."""
    from utils.permission import _bearer_token

    try:
        claims = jwt.decode(_bearer_token(raw_header), options={"verify_signature": False})
    except Exception:
        return False
    return isinstance(claims, dict) and "user_type" in claims


def _is_public_request(request) -> bool:
    from utils.public_endpoint import public_methods

    if request.method == "OPTIONS":
        return True
    view = (getattr(request, "parser_context", None) or {}).get("view")
    return view is not None and request.method in public_methods(view)


class DefaultJWTAuthentication(BaseAuthentication):
    """Default authentication for every view without its own classes.

    Lenient: a valid main access token sets request.user (TokenPrincipal) and
    request.auth; no token, or one that fails any check, leaves the request
    anonymous instead of failing it, and RequireLogin refuses it.

    On a public method (OPTIONS, or one listed by @public_endpoint) it does
    nothing, as before this class existed: the view reads the token itself
    when it cares (JWTUtils), a visitor with an expired token still gets the
    page, and a partner key sent as `Bearer <key>` (KKEM @token_required) is
    neither checked as a user token nor logged as a rejected one.
    """

    def authenticate(self, request):
        from utils.exception import UnauthorizedAccessException
        from utils.permission import TokenPrincipal, authenticated_payload

        raw_header = get_authorization_header(request)
        if not raw_header or _is_public_request(request):
            return None
        if _looks_like_launchpad_token(raw_header):
            return None
        try:
            payload = authenticated_payload(request)
        except UnauthorizedAccessException:
            return None
        return TokenPrincipal(payload), payload

    def authenticate_header(self, request):
        return 'Bearer realm="api"'


class RequireLogin(BasePermission):
    """Default permission: a logged-in caller, unless the view is public.

    Not DRF's IsAuthenticated: views that authenticate with
    authentication_classes = [CustomizePermission] or LaunchpadJWTPermission
    get request.user = None and only request.auth. Any authenticator that
    accepted a token sets request.auth, so that is what counts here.
    """

    def has_permission(self, request, view):
        from utils.permission import INVALID_HEADER_MESSAGE, _invalid_token
        from utils.public_endpoint import public_methods

        if request.method == "OPTIONS" or request.method in public_methods(view):
            return True
        if request.auth is not None:
            return True
        has_header = bool(get_authorization_header(request))
        if default_auth_mode() == "log":
            security_log.warning(
                "auth_default_would_deny method=%s path=%s view=%s.%s token=%s",
                request.method, request.path, type(view).__module__,
                type(view).__name__, "invalid" if has_header else "none",
            )
            return True
        raise _invalid_token(None if has_header else INVALID_HEADER_MESSAGE)
