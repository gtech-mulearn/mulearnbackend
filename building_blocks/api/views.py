"""The base views every new endpoint builds on (issue 0026, docs/architecture/04-module-rules.md#authorization).

- **MuLearnAPIView** is authenticated by default: a caller without a valid token gets the token failure
  old clients refresh on. ``self.ok(data, status=200)`` returns the success envelope. Errors are raised,
  never built by hand: the exception handler renders them (building_blocks/api/exceptions.py).
- **PublicAPIView** is the only way to let anonymous callers in. It states a ``public_reason`` and is
  listed in tests/architecture/allowlists/public_views.txt. A view without a reason fails at import.
- **InternalAPIView** is for service clients, such as the Discord bot, and only them. It states the
  ``required_scope`` a client must hold, and is routed under /api/v1/internal/ (issue 0090,
  building_blocks/api/service_authentication.py). A call with ``X-Dry-Run: true`` writes nothing:
  it runs in a transaction that is always rolled back (building_blocks/api/dry_run.py).

Throttling, renderers and parsers come from the project's REST_FRAMEWORK settings. Neither view
paginates: list endpoints add keyset pagination (docs/architecture/07-api-standards.md).

Caching: a response to a caller with a valid token is ``Cache-Control: private, no-store``, and a
PublicAPIView's responses vary on ``Authorization`` (docs/architecture/07-api-standards.md#caching-headers).

What the rule can't stop: code that patches MuLearnAPIView itself, or sets attributes on a view
instance from outside the view. ViewSets can't be used: ViewSetMixin redefines initialize_request.
"""

import inspect

from django.core.exceptions import ImproperlyConfigured
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.functional import SimpleLazyObject
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from building_blocks.api.authentication import RequireToken, TokenAuthentication
from building_blocks.api.dry_run import DRY_RUN_HEADER, check_dry_run, is_dry_run
from building_blocks.api.schema import InternalAutoSchema
from building_blocks.api.service_authentication import RequireService, ServiceAuthentication, require_service
from building_blocks.auth.service_clients import SCOPE
from building_blocks.authz.core import ANONYMOUS, principal_of
from building_blocks.observability.context import current_request_id
from building_blocks.persistence.dry_run import dry_run

# Methods a subclass may not redefine, itself or through a mixin: together they decide who gets in.
GUARDED_METHODS = (
    "get_permissions",
    "check_permissions",
    "get_authenticators",
    "perform_authentication",
    "initial",
    "__init_subclass__",
    "dispatch",
    "initialize_request",
    "permission_denied",
    # How an instance is built and how errors and responses leave it: each could swap a guarded
    # method on the instance, skip the exception handler, or drop the caching headers.
    "as_view",
    "__init__",
    "setup",
    "__getattribute__",
    "handle_exception",
    "finalize_response",
)
# as_view() arguments become instance attributes; these may never be set that way.
GUARDED_INITKWARGS = frozenset(GUARDED_METHODS) | {
    "authentication_classes",
    "permission_classes",
    "public_reason",
    "required_scope",
}


def _is_base(cls, name: str) -> bool:
    # By name, because each base is checked while it is being defined, before its name is bound. Only
    # a class in this module can match.
    return any(base.__module__ == __name__ and base.__qualname__ == name for base in cls.__mro__)


def _is_public(cls) -> bool:
    return _is_base(cls, "PublicAPIView")


def _is_internal(cls) -> bool:
    return _is_base(cls, "InternalAPIView")


def _check_permissions_start_with(cls, first: type, advice: str) -> None:
    permissions = cls.permission_classes
    if (
        not isinstance(permissions, list | tuple)
        or not permissions
        or permissions[0] is not first
        or any(isinstance(p, type) and issubclass(p, AllowAny) for p in permissions)
    ):
        raise ImproperlyConfigured(
            f"{cls.__qualname__} could let anyone in: permission_classes must be a list or tuple that starts with "
            f"{first.__name__} and has no AllowAny. {advice}"
        )


def _check_internal(cls) -> None:
    name = cls.__qualname__
    if _is_public(cls):
        raise ImproperlyConfigured(f"{name} is both a PublicAPIView and an InternalAPIView: it can be only one.")
    _check_permissions_start_with(cls, RequireService, "Internal views are for service clients only.")
    if cls.__module__ == __name__ and name == "InternalAPIView":
        return  # the base itself
    scope = getattr(cls, "required_scope", None)
    if not isinstance(scope, str) or not SCOPE.fullmatch(scope):
        raise ImproperlyConfigured(
            f"{name} is an InternalAPIView, so it must set required_scope to '<module>.<action>', "
            f"such as 'contributions.write': not {scope!r}."
        )


def check_access_rule(cls) -> None:
    """Raise ImproperlyConfigured if ``cls`` could let a caller in that the rule keeps out.

    Run at import by MuLearnAPIView.__init_subclass__, for an early, readable error, and on every
    subclass by the fitness test (tests/architecture/test_public_views.py), which also catches a mixin
    whose __init_subclass__ skips the import check. A module-level function, not a method, so a
    subclass can't redefine it.
    """
    name = cls.__qualname__
    if type(cls) is not type:
        # A metaclass can change how the class is built or called; the views have none.
        raise ImproperlyConfigured(f"{name} has a custom metaclass, {type(cls).__qualname__}: API views may not.")
    for method in GUARDED_METHODS:
        # The attribute the MRO resolves to, so a mixin earlier in the MRO counts as a redefinition.
        if inspect.getattr_static(cls, method) is not inspect.getattr_static(MuLearnAPIView, method):
            raise ImproperlyConfigured(f"{name} redefines {method}, which decides who may call it.")
    if _is_internal(cls):
        if list(cls.authentication_classes) != [ServiceAuthentication]:
            raise ImproperlyConfigured(
                f"{name} changes authentication_classes: internal views authenticate service clients only."
            )
        _check_internal(cls)
        return
    if list(cls.authentication_classes) != [TokenAuthentication]:
        raise ImproperlyConfigured(f"{name} changes authentication_classes: API views authenticate by token only.")
    if _is_public(cls):
        if cls.__module__ == __name__ and name == "PublicAPIView":
            return  # the base itself
        # Its own, not inherited: every public endpoint says why it is public.
        reason = cls.__dict__.get("public_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ImproperlyConfigured(
                f"{name} is a PublicAPIView, so it must set public_reason: why anyone may call it."
            )
        return
    _check_permissions_start_with(
        cls, RequireToken, "For a public endpoint, subclass PublicAPIView and set public_reason."
    )


class MuLearnAPIView(APIView):
    """An endpoint for token callers. ``request.user`` is a TokenUser with the caller's ``user_id``, and
    ``request.principal`` the caller with their verified grants (building_blocks/authz/core.py).

    On every request the token is read by TokenAuthentication alone, whatever ``authentication_classes``
    says, and RequireToken runs before the view's own permission classes, whatever those are. Only a
    PublicAPIView skips RequireToken. An InternalAPIView reads service credentials instead, with
    ServiceAuthentication alone, and RequireService and its ``required_scope`` take RequireToken's place.
    A view may add permission classes after RequireToken; a subclass that could let anyone in, or
    redefines how access is checked, fails at import.
    """

    # Set here, not taken from the project defaults, which still allow anyone (ADR-007, Phase 5).
    authentication_classes = (TokenAuthentication,)
    permission_classes = (RequireToken,)

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        check_access_rule(cls)

    @classmethod
    def as_view(cls, **initkwargs):
        # Django sets every as_view() argument on the instance, so an argument could replace a guarded
        # method (as_view(check_permissions=...)) or the access classes.
        refused = sorted(GUARDED_INITKWARGS & initkwargs.keys())
        if refused:
            raise ImproperlyConfigured(
                f"{cls.__qualname__}.as_view() was given {', '.join(refused)}, which decide who may call it."
            )
        return super().as_view(**initkwargs)

    def dispatch(self, request, *args, **kwargs):
        if isinstance(self, InternalAPIView) and is_dry_run(request):
            # Rolled back whatever happens; check_permissions refuses a value but true or false.
            with dry_run():
                response = super().dispatch(request, *args, **kwargs)
            response[DRY_RUN_HEADER] = "true"
            return response
        return super().dispatch(request, *args, **kwargs)

    def get_authenticators(self):
        if isinstance(self, InternalAPIView):
            return [ServiceAuthentication()]
        return [TokenAuthentication()]

    def initial(self, request, *args, **kwargs):
        if isinstance(self, InternalAPIView):
            # Anonymous until check_permissions has checked the service client.
            request.principal = ANONYMOUS
        else:
            # request.principal is set before DRF authenticates and runs the permission classes, so a
            # permission class can read grants (ADR-007). It is lazy: the grants load on first use, after
            # the token is read, and a view that never decides loads none.
            request.principal = SimpleLazyObject(lambda: principal_of(request))
        super().initial(request, *args, **kwargs)

    def check_permissions(self, request):
        if isinstance(self, InternalAPIView):
            # Before the view's own permission classes, so they can read the principal.
            request.principal = require_service(request, self)
            check_dry_run(request)
        elif not isinstance(self, PublicAPIView) and not RequireToken().has_permission(request, self):
            self.permission_denied(request)
        super().check_permissions(request)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if isinstance(self, PublicAPIView):
            # The same URL answers anonymous and token callers differently.
            patch_vary_headers(response, ("Authorization",))
        # _user, not user: reading request.user here would authenticate again, after an error too.
        user = getattr(request, "_user", None)
        if getattr(user, "is_authenticated", False):
            patch_cache_control(response, private=True, no_store=True)
        return response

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


class InternalAPIView(MuLearnAPIView):
    """An endpoint for service clients, routed under /api/v1/internal/ (modules/internal_urls.py).

    The client signs in with ``Authorization: Service <name>:<secret>`` and must hold the view's
    ``required_scope``, "<module>.<action>". ``request.user`` is a ServiceUser, and ``request.principal``
    the member the client acts for (``X-Act-As-Discord-Id``, with the ``discord_member`` capability) or
    the client alone (building_blocks/api/service_authentication.py). A token caller gets 401.
    """

    authentication_classes = (ServiceAuthentication,)
    permission_classes = (RequireService,)
    required_scope: str
    # The OpenAPI schema shows the service-client scheme alone (building_blocks/api/schema.py).
    schema = InternalAutoSchema()
