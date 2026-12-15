"""Who may do what: principals, grants and the policy registry (issue 0027, ADR-007,
docs/architecture/08-auth-and-permissions.md).

A caller is a Principal holding Grants: a role held within a scope. Only verified grants authorize,
and a decision is the union of per-grant decisions:

    allowed(principal, action, resource) = any(policy(grant, resource) for each verified grant)

A policy reads one grant at a time, so a combination of roles never allows more than its parts
(tests/test_authz.py checks it with a property test). Services decide: a command calls require()
before it changes anything, and a view's permission classes are at most an early 403.

    @policy("contributions.appraise")
    def can_appraise(grant, submission) -> bool:
        return grant.role == "Appraiser" and scope_covers(grant, "ig", submission.ig_id)

    require(principal, "contributions.appraise", resource=submission)  # raises NotAllowed

principal_of() loads grants from user_role_link: active, verified, unrevoked links only. A link with
an interest group is a grant scoped to it ("ig"); one without is global. The other scope types
arrive with identity_access (Phase 5), which will also cache grants between requests.

**Every member holds MEMBER.** An active user also holds a global, verified MEMBER grant, whether or
not a link gives it to them: "Mulearner", the role signup gives a member who picks no other
(decision of 2026-12-15). So a policy for what any member may do, such as recording their own
submission, checks for MEMBER. A suspended or deleted user holds no grant at all, not even one a
verified link gives them.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from building_blocks.errors import Forbidden, error_code

GLOBAL_SCOPE = "global"
IG_SCOPE = "ig"
CHAPTER_SCOPE = "chapter_path"
SCOPE_TYPES = frozenset({GLOBAL_SCOPE, "state", "district", "campus", IG_SCOPE, "lc", CHAPTER_SCOPE})
VERIFIED = "verified"
# utils.types.RoleType.MULEARNER: "Default role for a registered member of the community".
MEMBER = "Mulearner"
ACTION_FORMAT = re.compile(r"[a-z_]+\.[a-z_]+")

Policy = Callable[["Grant", Any], bool]


@error_code("identity_access.forbidden", "Not allowed")
class NotAllowed(Forbidden):
    """No verified grant's policy allows the action."""


@dataclass(frozen=True)
class Grant:
    """A role held within a scope. ``status`` is "verified" or a state that authorizes nothing."""

    role: str
    scope_type: str
    scope_id: str
    status: str

    def __post_init__(self):
        if not isinstance(self.role, str) or not self.role:
            raise ValueError("A grant names its role.")
        if self.scope_type not in SCOPE_TYPES:
            raise ValueError(f"{self.scope_type!r} isn't a scope type: {sorted(SCOPE_TYPES)}.")
        if not isinstance(self.scope_id, str) or (self.scope_type == GLOBAL_SCOPE) != (self.scope_id == ""):
            raise ValueError("A global grant has no scope id, and any other grant has one.")

    @property
    def verified(self) -> bool:
        return self.status == VERIFIED


@dataclass(frozen=True)
class Principal:
    """The caller: a user, a service client (``client_id``), or nobody (ANONYMOUS)."""

    user_id: str | None
    grants: tuple[Grant, ...] = ()
    client_id: str | None = None

    def __post_init__(self):
        if not isinstance(self.grants, tuple) or not all(isinstance(grant, Grant) for grant in self.grants):
            raise TypeError("A principal's grants are a tuple of Grant.")


ANONYMOUS = Principal(user_id=None)

_policies: dict[str, Policy] = {}


def policy(action: str):
    """Register ``fn(grant, resource) -> bool`` as the policy for ``action``, "<module>.<action>".

    It sees one grant at a time and allows only by returning True."""
    if not isinstance(action, str) or not ACTION_FORMAT.fullmatch(action):
        raise ValueError(f"Action {action!r} must be '<module>.<action>': lowercase letters and underscores.")

    def register(fn: Policy) -> Policy:
        if not callable(fn):
            raise TypeError(f"@policy({action!r}) decorates a function of (grant, resource), not {fn!r}.")
        if action in _policies:
            raise ValueError(f"{action!r} already has a policy, {_policies[action].__qualname__}.")
        _policies[action] = fn
        return fn

    return register


def policies() -> dict[str, Policy]:
    """Every registered action and its policy. A copy: register with @policy."""
    return dict(_policies)


def allows(principal: Principal, action: str, resource: Any = None) -> bool:
    """True if a single verified grant of ``principal`` is allowed ``action`` on ``resource``."""
    if not isinstance(principal, Principal):
        raise TypeError(f"allows() needs a Principal, not {type(principal).__name__}.")
    try:
        check = _policies[action]
    except KeyError:
        # A typo or a policies module nobody imported: fail loudly, not as a 403 for everyone.
        raise LookupError(f"No policy is registered for {action!r}.") from None
    # `is True`, so a policy that returns something merely truthy allows nothing.
    return any(check(grant, resource) is True for grant in principal.grants if grant.verified)


def require(principal: Principal, action: str, resource: Any = None) -> None:
    """Raise NotAllowed (403, identity_access.forbidden) unless a verified grant allows ``action``."""
    if not allows(principal, action, resource):
        raise NotAllowed()


def scope_covers(grant: Grant, scope_type: str, scope_id: str | None) -> bool:
    """True if ``grant``'s scope covers a resource in scope ``(scope_type, scope_id)``.

    A global grant covers everything. A chapter grant covers its subtree: "IN/KL" covers "IN/KL" and
    "IN/KL/EKM/c-1a2b" but not "IN/KLX" (ADR-028). Any other grant covers its own scope only, and a
    resource outside every scope (``scope_id`` None or empty) only a global grant covers."""
    if grant.scope_type == GLOBAL_SCOPE:
        return True
    if not scope_id or grant.scope_type != scope_type:
        return False
    if scope_type == CHAPTER_SCOPE:
        return scope_id == grant.scope_id or scope_id.startswith(f"{grant.scope_id}/")
    return scope_id == grant.scope_id


def load_grants(user_id: str) -> tuple[Grant, ...]:
    """``user_id``'s grants: MEMBER first, then one per active, verified, unrevoked role link, in a
    stable order. None at all unless the user is active: not suspended, not deleted."""
    from building_blocks.authz.models import RoleLinkRow, UserRow  # models: import once apps are ready

    active = UserRow.objects.filter(
        id=user_id, suspended_at__isnull=True, suspended_by__isnull=True, deleted_at__isnull=True
    ).exists()
    if not active:
        return ()
    links = (
        RoleLinkRow.objects.filter(user_id=user_id, verified=True, is_active=True, revoked_at__isnull=True)
        .order_by("role__title", "ig_id")
        .values_list("role__title", "ig_id")
    )
    member = Grant(role=MEMBER, scope_type=GLOBAL_SCOPE, scope_id="", status=VERIFIED)
    grants = (
        Grant(role=title, scope_type=IG_SCOPE if ig_id else GLOBAL_SCOPE, scope_id=ig_id or "", status=VERIFIED)
        for title, ig_id in links
    )
    # Two links to the same role and scope are one grant, and so is a global Mulearner link.
    return tuple(dict.fromkeys((member, *grants)))


_MEMO = "_mulearn_principal"


def principal_of(request) -> Principal:
    """The caller of ``request``, with their grants, loaded once per request and user.

    A caller without a valid token is ANONYMOUS. ``request.user`` is read, so a DRF request
    authenticates here if it hasn't yet."""
    user = getattr(request, "user", None)
    user_id = getattr(user, "user_id", None) if getattr(user, "is_authenticated", False) else None
    memo = getattr(request, _MEMO, None)
    if memo is not None and memo[0] == user_id:
        return memo[1]
    principal = Principal(user_id=user_id, grants=load_grants(user_id)) if user_id else ANONYMOUS
    setattr(request, _MEMO, (user_id, principal))
    return principal
