import logging
from functools import wraps
from db.user import UserMentor
from utils.response import CustomResponse
import datetime
from datetime import datetime
import time

# pyrefly: ignore [missing-import]
import jwt
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpRequest
from rest_framework import authentication
from rest_framework.authentication import get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

from mulearnbackend.settings import SECRET_KEY
from utils.utils import DateTimeUtils
from .exception import UnauthorizedAccessException
from .response import CustomResponse

from db.user import DynamicRole, DynamicUser, UserRoleLink
from utils.types import RoleType

security_log = logging.getLogger("security")


def check_token_family(payload, family):
    """Security audit C2/H13: refuse a token from the wrong family.

    All token families are signed with the same key, so the signature alone
    does not say what a token is for. Main-app routes accept only main access
    tokens (no `user_type`); Launchpad routes accept only Launchpad access
    tokens (`user_type` is company or recruiter). Refresh tokens are accepted
    only by the refresh endpoints, which decode them themselves.
    """
    token_type = payload.get("tokenType")
    user_type = payload.get("user_type")
    if family == "main":
        ok = token_type == "access" and user_type is None
    else:
        ok = token_type == "access" and user_type in ("company", "recruiter")
    if not ok:
        security_log.warning(
            "token_family_rejected family=%s tokenType=%s user_type=%s user_id=%s",
            family, token_type, user_type, payload.get("id"),
        )
        raise UnauthorizedAccessException("Token Expired or Invalid")


def mentor_active_required(func):
    @wraps(func)
    def wrapper(self, request, *args, **kwargs):
        user_id = JWTUtils.fetch_user_id(request)
        if not UserMentor.objects.filter(user_id=user_id, is_active=True).exists():
            return CustomResponse(
                general_message="Your mentor account is deactivated. Please contact an administrator."
            ).get_failure_response(status_code=403)
        return func(self, request, *args, **kwargs)
    return wrapper

# def get_current_utc_time():
#     return format_time(datetime.utcnow())


def format_time(date_time):
    formatted_time = date_time.strftime("%Y-%m-%d %H:%M:%S%z")
    return datetime.strptime(formatted_time, "%Y-%m-%d %H:%M:%S%z")


class CustomizePermission(BasePermission):
    """
    Custom permission class to authenticate user based on bearer token.

    Attributes:
        token_prefix (str): The prefix of the token in the header.
        secret_key (str): The secret key to verify the token signature.
    """

    token_prefix = "Bearer"
    secret_key = SECRET_KEY

    def has_permission(self, request, view):
        try:
            JWTUtils.is_jwt_authenticated(request)
            return True
        except UnauthorizedAccessException as e:
            raise e
        except Exception as e:
            raise UnauthorizedAccessException(str(e))

    def authenticate(self, request):
        """
        Authenticates the user based on the bearer token in the header.

        Args:
            request (HttpRequest): The HTTP request object.

        Returns:
            tuple: A tuple of (user, token_payload) if authentication is successful.

        Raises:
            UnauthorizedAccessException: If authentication fails.
        """
        return JWTUtils.is_jwt_authenticated(request)

    def authenticate_header(self, request):
        """
        Returns a string value for the WWW-Authenticate header.

        Args:
            request (HttpRequest): The HTTP request object.

        Returns:
            str: The value for the WWW-Authenticate header.
        """
        return f'{self.token_prefix} realm="api"'


class OptionalAuthentication(authentication.BaseAuthentication):
    """
    Authentication class for endpoints that should serve both authenticated
    and unauthenticated users. Unlike CustomizePermission, a missing
    Authorization header is treated as an anonymous request instead of
    being rejected. A token that IS present must still be valid.

    Use this in `authentication_classes` (with no `permission_classes` /
    `role_required`) on any view that wants to branch its own behavior via
    `JWTUtils.is_logged_in(request)` rather than requiring auth outright.
    """

    token_prefix = "Bearer"
    secret_key = SECRET_KEY

    def authenticate(self, request):
        # Only the presence of a header is checked here; is_jwt_authenticated
        # decodes and validates it (unreadable bytes -> 403, not a 500).
        if not get_authorization_header(request):
            return None
        return JWTUtils.is_jwt_authenticated(request)

    def authenticate_header(self, request):
        return f'{self.token_prefix} realm="api"'


# 1.91 renamed the per-IG campus lead role "{code} CampusLead" -> "{code} CampusIGLead"
# (db-scripts alter-1.91.sql renames the stored roles and keeps their holders). Tokens
# issued before the release still carry the old title until they expire, so treat
# the old title as the new one. The core "Campus Lead" role (with a space) is not
# affected: it never ends in " CampusLead".
_LEGACY_IG_CAMPUS_LEAD_SUFFIX = " CampusLead"
_IG_CAMPUS_LEAD_SUFFIX = " CampusIGLead"


def _with_renamed_role_titles(roles):
    if not isinstance(roles, list):
        return roles
    extra = [
        r[: -len(_LEGACY_IG_CAMPUS_LEAD_SUFFIX)] + _IG_CAMPUS_LEAD_SUFFIX
        for r in roles
        if isinstance(r, str) and r.endswith(_LEGACY_IG_CAMPUS_LEAD_SUFFIX)
    ]
    return roles + [r for r in extra if r not in roles]


def _payload_cache_get(request, header):
    """
    Return the JWT payload already decoded for this request, or None.

    A view typically calls is_jwt_authenticated plus two or three fetch_*
    helpers, each of which used to verify the same token again. The decoded
    payload is kept on the underlying HttpRequest (the DRF Request wraps it, so
    both see the same cache) and is keyed on the raw header, so a request whose
    Authorization header changes is decoded afresh.
    """
    cached = getattr(getattr(request, "_request", request), "_jwt_payload_cache", None)
    if cached is not None and cached[0] == header:
        return cached[1]
    return None


def _payload_cache_set(request, header, payload):
    getattr(request, "_request", request)._jwt_payload_cache = (header, payload)


def _decoded_payload(request):
    header = authentication.get_authorization_header(request)
    payload = _payload_cache_get(request, header)
    if payload is None:
        token = header.decode("utf-8").split()
        payload = jwt.decode(
            token[1], settings.SECRET_KEY, algorithms=["HS256"], verify=True
        )
        _payload_cache_set(request, header, payload)
    return payload


class JWTUtils:
    @staticmethod
    def fetch_role(request):
        payload = _decoded_payload(request)
        roles = payload.get("roles")
        if roles is None:
            raise Exception(
                "The corresponding JWT token does not contain the 'roles' key"
            )
        return _with_renamed_role_titles(roles)

    @staticmethod
    def fetch_user_id(request):
        payload = _decoded_payload(request)
        user_id = payload.get("id")
        if user_id is None:
            raise Exception(
                "The corresponding JWT token does not contain the 'user_id' key"
            )
        return user_id

    @staticmethod
    def fetch_muid(request):
        payload = _decoded_payload(request)
        muid = payload.get("muid")
        if muid is None:
            raise Exception(
                "The corresponding JWT token does not contain the 'muid' key"
            )
        return muid

    @staticmethod
    def is_jwt_authenticated(request):
        token_prefix = "Bearer"
        secret_key = SECRET_KEY
        try:
            raw_header = get_authorization_header(request)
            auth_header = raw_header.decode("utf-8")
            if not auth_header or not auth_header.startswith(token_prefix):
                raise UnauthorizedAccessException("Invalid token header")

            token = auth_header[len(token_prefix):].strip()
            if not token:
                raise UnauthorizedAccessException("Empty Token")

            payload = _payload_cache_get(request, raw_header)
            if payload is None:
                payload = jwt.decode(token, secret_key, algorithms=["HS256"], verify=True)
                _payload_cache_set(request, raw_header, payload)

            user_id = payload.get("id")
            expiry = datetime.strptime(payload.get("expiry"), "%Y-%m-%d %H:%M:%S%z")

            if not user_id or expiry < DateTimeUtils.get_current_utc_time():
                raise UnauthorizedAccessException("Token Expired or Invalid")

            check_token_family(payload, "main")

            return None, payload
        except jwt.exceptions.InvalidSignatureError as e:
            raise UnauthorizedAccessException(
                {
                    "hasError": True,
                    "message": {"general": [str(e)]},
                    "statusCode": 1000,
                }
            ) from e
        except jwt.exceptions.DecodeError as e:
            raise UnauthorizedAccessException(
                {
                    "hasError": True,
                    "message": {"general": [str(e)]},
                    "statusCode": 1000,
                }
            ) from e
        except AuthenticationFailed as e:
            raise UnauthorizedAccessException(str(e)) from e
        except Exception as e:
            raise UnauthorizedAccessException(
                {
                    "hasError": True,
                    "message": {"general": [str(e)]},
                    "statusCode": 1000,
                }
            ) from e

    @staticmethod
    def is_logged_in(request):
        try:
            JWTUtils.is_jwt_authenticated(request)
            return True
        except UnauthorizedAccessException:
            return False


def role_required(roles):
    def decorator(view_func):
        def wrapped_view_func(obj, request, *args, **kwargs):
            for role in JWTUtils.fetch_role(request):
                if role in roles:
                    response = view_func(obj, request, *args, **kwargs)
                    return response
            res = CustomResponse(
                general_message="You do not have the required role to access this page."
            ).get_failure_response()
            return res

        return wrapped_view_func

    return decorator


# Endpoints that act on every user (announcements, pushes) require, besides the
# token's roles, a VERIFIED, active role link in the database. Answers are cached briefly.
# invalidate_verified_roles() should be called when a link's `verified` or
# `is_active` changes or a link is deleted. The role-management and verification
# endpoints do; other paths that change role links don't yet, and for those the
# 60 s TTL is the bound on how long a stale answer lasts.
VERIFIED_ROLES_CACHE_TTL = 60


def _verified_roles_cache_key(user_id):
    return f"verified_roles:{user_id}"


def verified_role_titles(user_id: str) -> frozenset[str]:
    key = _verified_roles_cache_key(user_id)
    try:
        titles = cache.get(key)
    except Exception:
        titles = None
    if titles is None:
        titles = frozenset(
            UserRoleLink.objects.filter(
                user_id=user_id, verified=True, is_active=True
            ).values_list("role__title", flat=True)
        )
        try:
            cache.set(key, titles, VERIFIED_ROLES_CACHE_TTL)
        except Exception:
            pass
    return titles


def invalidate_verified_roles(user_id: str) -> None:
    try:
        cache.delete(_verified_roles_cache_key(user_id))
    except Exception:
        pass


def verified_role_required(roles):
    def decorator(view_func):
        def wrapped_view_func(obj, request, *args, **kwargs):
            if any(role in roles for role in JWTUtils.fetch_role(request)):
                verified = verified_role_titles(JWTUtils.fetch_user_id(request))
                if any(role in roles for role in verified):
                    return view_func(obj, request, *args, **kwargs)
            return CustomResponse(
                general_message="You do not have the required role to access this page."
            ).get_failure_response()

        return wrapped_view_func

    return decorator



def _same_user_id(a, b) -> bool:
    """Ids compared the way the database and serializers treat them: spaces,
    case and UUID hyphens don't make two ids different."""
    def norm(x):
        return str(x).strip().lower().replace("-", "")
    return a is not None and b is not None and norm(a) == norm(b)


def includes_caller(request, user_ids) -> bool:
    """True when the calling user is one of `user_ids` (a list, or one id).

    Pass ids that were resolved the way they will be saved (from the database
    or the validated serializer data), not raw request values.
    """
    if not isinstance(user_ids, (list, tuple, set)):
        user_ids = [user_ids]
    caller = JWTUtils.fetch_user_id(request)
    return any(_same_user_id(u, caller) for u in user_ids)


def request_list(request, key):
    """Every value of a list field: all repeated form fields, or the JSON list.

    QueryDict.get() returns only the last repeated value, while serializers
    read all of them, so checks must use this.
    """
    data = request.data
    if hasattr(data, "getlist"):
        values = data.getlist(key)
        if len(values) == 1 and isinstance(values[0], (list, tuple)):
            return list(values[0])
        return values
    value = data.get(key)
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def refuse_own_role_change():
    """Security audit C1 (P0.4): nobody grants, verifies or removes their own
    role links. It always needs a different admin, so one account can't make
    its own access permanent."""
    return CustomResponse(
        general_message="You can't change your own roles. Ask another admin."
    ).get_unauthorized_response()

# Who may use a dynamic management type changes only when an admin edits it, but
# it was read from the database (two queries) on every guarded request, so it is
# cached for DYNAMIC_ACCESS_CACHE_TTL.
#
# The cache keys carry a version number, and every change bumps the version
# instead of deleting keys. A reader notes the version BEFORE it queries the
# database and stores what it read under that version. If a grant is revoked
# while a reader is between its query and its cache.set(), the reader's stale
# copy lands under the old version, which nobody reads any more, so a revoked
# grant can't be put back into the cache. (Deleting the key, as before, lost
# that race: the late cache.set() restored the old grants for a whole TTL.)
#
# One version covers every type: changes are rare admin actions, and a single
# counter is also what the all-types entry needs. Changes made through the
# dynamic management API call invalidate_dynamic_access(); grants removed or
# renamed some other way (a user or role deleted, a role renamed) bump it via
# the signals in utils.apps.
DYNAMIC_ACCESS_CACHE_TTL = 60 * 5
_DYNAMIC_ACCESS_VERSION_KEY = "dynamic_access:version"


def _dynamic_access_version():
    """The current version, or None when the cache can't be used (then nothing is cached)."""
    try:
        version = cache.get(_DYNAMIC_ACCESS_VERSION_KEY)
        if version is None:
            # Start from the clock rather than 0, so a version key that was evicted
            # and re-created can't come back to a number older entries still use.
            cache.add(_DYNAMIC_ACCESS_VERSION_KEY, time.time_ns(), None)
            version = cache.get(_DYNAMIC_ACCESS_VERSION_KEY)
        return version
    except Exception:
        return None


def _dynamic_access_cache_key(version, type):
    return f"dynamic_access:v{version}:{type}"


def _cached(key_suffix, load):
    version = _dynamic_access_version()
    if version is None:
        return load()
    key = _dynamic_access_cache_key(version, key_suffix)
    try:
        access = cache.get(key)
    except Exception:
        access = None
    if access is None:
        access = load()
        try:
            cache.set(key, access, DYNAMIC_ACCESS_CACHE_TTL)
        except Exception:
            # The cache is an optimisation; access checks must work without Redis.
            pass
    return access


def get_dynamic_access(type):
    return _cached(type, lambda: {
        "roles": list(
            DynamicRole.objects.filter(type=type).values_list('role__title', flat=True)
        ),
        "users": list(
            DynamicUser.objects.filter(type=type).values_list('user__id', flat=True)
        ),
    })


def _load_all_dynamic_access():
    access = {}
    for type, title in DynamicRole.objects.values_list("type", "role__title"):
        access.setdefault(type, {"roles": [], "users": []})["roles"].append(title)
    for type, user_id in DynamicUser.objects.values_list("type", "user_id"):
        access.setdefault(type, {"roles": [], "users": []})["users"].append(user_id)
    return access


def get_all_dynamic_access():
    """
    {type: {"roles": [...], "users": [...]}} for every type present in
    dynamic_role / dynamic_user. Used where all types are needed at once (the
    user's dynamic_type list on /dashboard/user/info/).
    """
    return _cached("__all__", _load_all_dynamic_access)


def invalidate_dynamic_access(type=None):
    """
    Make every cached access list stale (all types: one version covers them).
    ``type`` is kept for existing callers.

    Bumps now and, inside a transaction, again once it commits: until then other
    connections still read the old rows, and a reader that fills the cache in
    between would otherwise store them under the new version.
    """
    _bump_dynamic_access_version()
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(_bump_dynamic_access_version)


def _bump_dynamic_access_version():
    try:
        cache.incr(_DYNAMIC_ACCESS_VERSION_KEY)
    except ValueError:
        # No version yet (never read, or evicted): any fresh value differs from
        # the one a reader may still hold.
        try:
            cache.add(_DYNAMIC_ACCESS_VERSION_KEY, time.time_ns(), None)
        except Exception:
            pass
    except Exception:
        pass


def dynamic_role_required(type):
    def decorator(view_func):
        def wrapped_view_func(obj, request, *args, **kwargs):
            access = get_dynamic_access(type)
            roles = set(access["roles"])
            for role in JWTUtils.fetch_role(request):
                if role in roles:
                    response = view_func(obj, request, *args, **kwargs)
                    return response
            dynamic_users = access["users"]
            user = JWTUtils.fetch_user_id(request)
            if user in dynamic_users:
                response = view_func(obj, request, *args, **kwargs)
                return response
            res = CustomResponse().get_unauthorized_response()
            return res

        return wrapped_view_func

    return decorator


def has_capability(user_id, jwt_roles, management_type, allow_admin=True) -> bool:
    """True when the caller is a verified Admin (if allow_admin) or holds the
    given dynamic management capability via DynamicUser or a verified DynamicRole."""
    jwt_role_set = set(jwt_roles or [])
    verified = None

    def get_verified():
        nonlocal verified
        if verified is None:
            verified = set(verified_role_titles(user_id))
        return verified

    if allow_admin and RoleType.ADMIN.value in jwt_role_set:
        if RoleType.ADMIN.value in get_verified():
            return True

    access = get_dynamic_access(management_type)
    if user_id in access["users"]:
        return True

    dynamic_roles = set(access["roles"])
    if dynamic_roles & jwt_role_set:
        if dynamic_roles & get_verified():
            return True
    return False


def capability_required(management_type: str, allow_admin: bool = True):
    """Reusable DRF method decorator granting access to verified Admins (by
    default) plus any user or verified role assigned to `management_type` in
    DynamicUser / DynamicRole."""
    def decorator(view_func):
        @wraps(view_func)
        def wrapped_view_func(obj, request, *args, **kwargs):
            user_id = JWTUtils.fetch_user_id(request)
            jwt_roles = JWTUtils.fetch_role(request)
            if has_capability(user_id, jwt_roles, management_type, allow_admin=allow_admin):
                return view_func(obj, request, *args, **kwargs)
            return CustomResponse(
                general_message="You do not have permission to access this resource."
            ).get_failure_response()

        return wrapped_view_func

    return decorator

class RoleRequired:
    """
    Class-based view that restricts access to views based on user roles.

    Usage:
    @method_decorator(RoleRequired([RoleType.ADMIN.value]))
    def my_view(request, arg1, arg2):
        ...
    """

    def __init__(self, roles: list):
        # If a RoleType enum is provided, use its value instead. Done once here
        # rather than rewriting the list on every request.
        self.roles = [
            role.value if isinstance(role, RoleType) else role for role in roles
        ]

    def __call__(self, view_func):
        def wrapped_view_func(obj, request: HttpRequest, *args, **kwargs):
            # Check if the user has one of the allowed roles
            for jwt_role in JWTUtils.fetch_role(request):
                if jwt_role in self.roles:
                    response = view_func(obj, request, *args, **kwargs)
                    return response

            # If the user does not have the required role, return a failure response
            return CustomResponse(
                general_message="You do not have the required role to access this page."
            ).get_failure_response()

        return wrapped_view_func


class BackendApiKeyPermission(BasePermission):
    """
    Check for BACKEND_API_KEY in the headers.
    """
    def has_permission(self, request, view):
        api_key = request.headers.get("Api-Key")
        return api_key == settings.BACKEND_API_KEY


class MediaServicePermission(BasePermission):
    """
    Calls between the backend and the media worker (mulearn-media-worker).
    Header X-Media-Service-Key must equal MEDIA_SERVICE_SECRET. Kept separate
    from BACKEND_API_KEY so the worker cannot call other Api-Key endpoints.
    """
    def has_permission(self, request, view):
        import hmac

        expected = getattr(settings, "MEDIA_SERVICE_SECRET", "") or ""
        given = request.headers.get("X-Media-Service-Key") or ""
        return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())
