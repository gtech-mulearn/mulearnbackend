"""How a service client calls an InternalAPIView (issue 0090, ADR-046, docs/architecture/08-auth-and-permissions.md).

- **Signing in.** The client sends ``Authorization: Service <name>:<secret>``. ServiceAuthentication
  checks it (building_blocks/auth/service_clients.py) and puts a ``ServiceUser`` on the request. A
  request with any other scheme, or none, is unauthenticated, so an internal view answers 401.
- **What a view requires.** require_service() runs before the view's own permission classes,
  whatever those are. In order:
  1. the caller is a service client (401 otherwise);
  2. the client holds the view's ``required_scope`` (403 ``identity_access.scope_missing``);
  3. the client is within its quota this minute (429, with Retry-After);
  4. if the request names a member in ``X-Act-As-Discord-Id``, the client holds the
     ``discord_member`` capability (403 ``identity_access.act_as_refused``), the value is a Discord
     id (400 ``identity_access.invalid_act_as``) and an active member has it (404
     ``identity_access.member_not_linked``).
- **Who the caller is.** ``request.principal`` is the acting member, with their grants, stamped
  with the client's id; without the header it is the client alone, with no user and no grants.
  Every act_as use is logged with the client, the member's user id and the route. audit_event
  (ADR-032) doesn't exist yet: the log line stands in for it.
- **A view made for a member** lists ActsForMember after RequireService: a request that names no
  member in ``X-Act-As-Discord-Id`` gets 400 ``identity_access.act_as_required``.

Changes to this file need two reviewers (scripts/two_reviewers.py).
"""

import logging
from dataclasses import dataclass

from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.permissions import BasePermission
from rest_framework.throttling import BaseThrottle

from building_blocks.auth import service_clients
from building_blocks.authz.core import Principal, load_grants
from building_blocks.errors import Forbidden, NotFound, ValidationFailed, error_code
from building_blocks.observability.context import bind_user_id

logger = logging.getLogger(__name__)

SCHEME = b"service"
ACT_AS_HEADER = "X-Act-As-Discord-Id"
INVALID_CREDENTIALS = "Invalid service credentials."


@error_code("identity_access.scope_missing", "Scope missing")
class ScopeMissing(Forbidden):
    public_message = "This service client may not call this endpoint."


@error_code("identity_access.act_as_refused", "Can't act for a member")
class ActAsRefused(Forbidden):
    public_message = "This service client may not act for a member."


@error_code("identity_access.invalid_act_as", "Invalid member to act for")
class InvalidActAs(ValidationFailed):
    public_message = f"{ACT_AS_HEADER} must be a Discord id: 17 to 20 digits."


@error_code("identity_access.member_not_linked", "No member has this Discord id")
class MemberNotLinked(NotFound):
    public_message = "No active member has this Discord id."


@error_code("identity_access.act_as_required", "Name the member")
class ActAsRequired(ValidationFailed):
    public_message = f"This call is made for a member: name them in {ACT_AS_HEADER}."


@dataclass(frozen=True)
class ServiceUser:
    """A service client as ``request.user``. It has no ``user_id``: it is not a member, and
    principal_of() reads it as anonymous. Never staff or a superuser."""

    client_id: str
    name: str
    scopes: frozenset
    act_as: frozenset
    quota_per_minute: int
    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False

    @property
    def pk(self) -> str:
        # DRF's per-user throttles key on request.user.pk; no member's id can look like this.
        return f"service:{self.client_id}"


class ServiceAuthentication(BaseAuthentication):
    """``Authorization: Service <name>:<secret>``. Any other scheme, or none, is unauthenticated."""

    def authenticate(self, request):
        parts = get_authorization_header(request).split(None, 1)
        if not parts or parts[0].lower() != SCHEME:
            return None
        try:
            credentials = parts[1].decode("utf-8") if len(parts) == 2 else ""
        except UnicodeDecodeError:
            raise exceptions.AuthenticationFailed(INVALID_CREDENTIALS) from None
        name, separator, secret = credentials.strip().partition(":")
        if not separator:
            raise exceptions.AuthenticationFailed(INVALID_CREDENTIALS)
        try:
            client = service_clients.authenticate(name, secret, ident=BaseThrottle().get_ident(request))
        except service_clients.InvalidCredentials:
            raise exceptions.AuthenticationFailed(INVALID_CREDENTIALS) from None
        except service_clients.TooManyAttempts as error:
            raise exceptions.Throttled(wait=error.wait) from None
        user = ServiceUser(
            client_id=client.id,
            name=client.name,
            scopes=frozenset(client.scopes),
            act_as=frozenset(client.act_as),
            quota_per_minute=client.quota_per_minute,
        )
        return user, None

    def authenticate_header(self, request):
        return 'Service realm="internal"'


class RequireService(BasePermission):
    """Service clients only. InternalAPIView runs require_service() before any permission class;
    this one keeps a view's own list honest."""

    def has_permission(self, request, view):
        return isinstance(request.user, ServiceUser)


class ActsForMember(BasePermission):
    """For an internal view made for a member, listed after RequireService: the request names the
    member in X-Act-As-Discord-Id (ActAsRequired otherwise)."""

    def has_permission(self, request, view):
        if getattr(request.principal, "user_id", None) is None:
            raise ActAsRequired()
        return True


def require_service(request, view) -> Principal:
    """The principal of an internal view's request, or the error that refuses it (module docstring)."""
    client = request.user
    if not isinstance(client, ServiceUser):
        raise exceptions.NotAuthenticated()
    scope = getattr(view, "required_scope", None)
    if not isinstance(scope, str) or scope not in client.scopes:
        raise ScopeMissing()
    try:
        service_clients.spend(client.client_id, client.quota_per_minute)
    except service_clients.QuotaExceeded as error:
        raise exceptions.Throttled(wait=error.wait) from None
    discord_id = request.headers.get(ACT_AS_HEADER)
    if discord_id is None:
        return Principal(user_id=None, client_id=client.client_id)
    if service_clients.DISCORD_MEMBER not in client.act_as:
        raise ActAsRefused()
    if not service_clients.DISCORD_ID.fullmatch(discord_id):
        raise InvalidActAs()
    user_id = service_clients.member_for_discord_id(discord_id)
    if user_id is None:
        raise MemberNotLinked()
    bind_user_id(user_id)
    logger.info(
        "service client %s acts as user %s: %s %s",
        client.name,
        user_id,
        request.method,
        request.path,
        extra={"service_client": client.name, "act_as_user_id": user_id},
    )
    return Principal(user_id=user_id, grants=load_grants(user_id), client_id=client.client_id)
