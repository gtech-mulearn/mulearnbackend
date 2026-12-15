"""MuLearnAPIView and PublicAPIView (issue 0026, docs/architecture/04-module-rules.md#authorization).

These tests use the configured token validator (settings.API_TOKEN_VALIDATOR, the legacy one) with
real tokens, so they check the behaviour clients see. tests/test_token_failure_parity.py compares the
failures with a legacy view's, case by case.
"""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from django.conf import settings
from django.core.checks.registry import registry
from django.core.exceptions import ImproperlyConfigured
from rest_framework.authentication import BasicAuthentication, SessionAuthentication
from rest_framework.permissions import (
    AllowAny,
    BasePermission,
    IsAdminUser,
    IsAuthenticated,
    IsAuthenticatedOrReadOnly,
)
from rest_framework.test import APIRequestFactory, force_authenticate

from building_blocks.api import MuLearnAPIView, PublicAPIView
from building_blocks.api.authentication import RequireToken, TokenAuthentication, TokenUser
from building_blocks.api.checks import check_token_validator
from building_blocks.api.views import check_access_rule
from building_blocks.observability import context

factory = APIRequestFactory()
USER_ID = "0b6e4c1e-2f0a-4c8e-9a51-0c2e1b7f4d10"
REQUEST_ID = "req_0123456789abcdef0123456789abcdef"


def token(*, user_id=USER_ID, expires_in=3600, key=None, **extra):
    expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    # A main access token: the validator refuses other token families (utils/permission.py check_token_family).
    payload = {
        "id": user_id,
        "muid": "asha@mulearn",
        "roles": [],
        "tokenType": "access",
        "expiry": expiry.strftime("%Y-%m-%d %H:%M:%S%z"),
    }
    payload.update(extra)
    return jwt.encode(payload, key or settings.SECRET_KEY, algorithm="HS256")


def call(view_class, authorization=None, method="get", **initkwargs):
    extra = {} if authorization is None else {"HTTP_AUTHORIZATION": authorization}
    request_token = context.request_id.set(REQUEST_ID)
    user_token = context.user_id.set(None)
    try:
        return view_class.as_view(**initkwargs)(getattr(factory, method)("/test/", **extra))
    finally:
        context.user_id.reset(user_token)
        context.request_id.reset(request_token)


def legacy_failure(message):
    """The body utils/permission.py raises for a token failure, which old clients refresh on."""
    return {"hasError": True, "message": {"general": [message]}, "statusCode": 1000}


class Profile(MuLearnAPIView):
    def get(self, request):
        return self.ok({"userId": request.user.user_id, "boundUserId": context.current_user_id()})

    def post(self, request):
        return self.ok({"created": True}, status=201)


class Calendar(PublicAPIView):
    public_reason = "The event calendar is shown on the public website."

    def get(self, request):
        return self.ok({"signedIn": request.user.is_authenticated})


# MuLearnAPIView: authenticated by default.


def test_an_anonymous_call_gets_the_legacy_token_failure():
    response = call(Profile)

    assert response.status_code == 403
    assert response.data == legacy_failure("Invalid token header")


@pytest.mark.parametrize("authorization", ["Basic dXNlcjpwYXNz", "Token abc", "Bearer", "Bearer not-a-token"])
def test_a_malformed_header_gets_a_legacy_token_failure(authorization):
    response = call(Profile, authorization)

    assert response.status_code == 403
    assert response.data["statusCode"] == 1000
    assert response.data["hasError"] is True


def test_an_expired_token_gets_the_legacy_token_failure():
    response = call(Profile, f"Bearer {token(expires_in=-60)}")

    assert response.status_code == 403
    assert response.data == legacy_failure("Token Expired or Invalid")


@pytest.mark.parametrize(
    "claims",
    [{"tokenType": "refresh"}, {"tokenType": None}, {"user_type": "company"}],
    ids=["refresh token", "no token type", "Launchpad token"],
)
def test_a_token_from_another_family_gets_the_legacy_token_failure(claims):
    # Every family is signed with the same key: only a main access token may call a view.
    response = call(Profile, f"Bearer {token(**claims)}")

    assert response.status_code == 403
    assert response.data == legacy_failure("Token Expired or Invalid")


def test_a_token_signed_with_another_key_gets_the_legacy_token_failure():
    response = call(Profile, f"Bearer {token(key='another-key-entirely-another-key-entirely')}")

    assert response.status_code == 403
    assert response.data == legacy_failure("Signature verification failed")


def test_an_authenticated_call_gets_the_envelope():
    response = call(Profile, f"Bearer {token()}")

    assert response.status_code == 200
    assert response.data == {
        "hasError": False,
        "statusCode": 200,
        "code": "ok",
        "message": {"general": [], "fields": {}},
        "response": {"userId": USER_ID, "boundUserId": USER_ID},
        "requestId": REQUEST_ID,
    }


def test_a_token_view_ignores_x_dry_run():
    # Only internal views take dry runs. A dry run would open a transaction, and this test has no
    # database access, so the call would fail if it did.
    request = factory.post("/test/", HTTP_AUTHORIZATION=f"Bearer {token()}", HTTP_X_DRY_RUN="true")
    request_token = context.request_id.set(REQUEST_ID)
    user_token = context.user_id.set(None)
    try:
        response = Profile.as_view()(request)
    finally:
        context.user_id.reset(user_token)
        context.request_id.reset(request_token)

    assert response.status_code == 201
    assert "X-Dry-Run" not in response


def test_ok_takes_a_success_status():
    response = call(Profile, f"Bearer {token()}", method="post")

    assert response.status_code == 201
    assert response.data["statusCode"] == 201
    assert response.data["response"] == {"created": True}


def test_ok_without_data_sends_an_empty_response():
    assert MuLearnAPIView().ok().data["response"] == {}


@pytest.mark.parametrize("status", [199, 204, 301, 400, 500])
def test_ok_refuses_a_status_that_is_not_a_success_with_a_body(status):
    with pytest.raises(ValueError, match="ok"):
        MuLearnAPIView().ok({}, status=status)


def test_the_caller_is_a_token_user_with_only_an_id():
    user = TokenUser(user_id=USER_ID)

    assert user.is_authenticated is True
    assert user.is_anonymous is False
    assert user.pk == USER_ID
    assert not hasattr(user, "roles")


def test_a_token_user_answers_the_attributes_drf_permissions_read():
    user = TokenUser(user_id=USER_ID)

    assert (user.is_active, user.is_staff, user.is_superuser) == (True, False, False)


def test_authentication_and_permissions_are_explicit_not_the_project_defaults():
    assert list(MuLearnAPIView.authentication_classes) == [TokenAuthentication]
    assert list(MuLearnAPIView.permission_classes) == [RequireToken]


def test_a_view_may_add_a_permission_class():
    class DenyAll(BasePermission):
        def has_permission(self, request, view):
            return False

    class Guarded(MuLearnAPIView):
        permission_classes = [RequireToken, DenyAll]

        def get(self, request):
            return self.ok()

    assert call(Guarded).data == legacy_failure("Invalid token header")
    assert call(Guarded, f"Bearer {token()}").status_code == 403


def test_an_admin_only_view_refuses_a_token_user_instead_of_crashing():
    class AdminsOnly(MuLearnAPIView):
        permission_classes = [RequireToken, IsAdminUser]

        def get(self, request):
            return self.ok()

    response = call(AdminsOnly, f"Bearer {token()}")

    assert (response.status_code, response.data["code"]) == (403, "forbidden")


# The access rule: nothing but PublicAPIView lets an anonymous caller in. Each way of opening a view is
# refused at import, and, set after the class exists (which no import check can see), refused at request time.


class AlwaysYes(BasePermission):
    """Stands in for any permission that allows on its own, such as a policy check without RequireToken."""

    def has_permission(self, request, view):
        return True


class AllowAnyToo(AllowAny):
    pass


OPENING_PERMISSIONS = {
    "empty list": lambda: [],
    "empty tuple": lambda: (),
    "AllowAny": lambda: [AllowAny],
    "AllowAny after RequireToken": lambda: [RequireToken, AllowAny],
    "a subclass of AllowAny": lambda: [AllowAnyToo],
    "IsAuthenticatedOrReadOnly": lambda: [IsAuthenticatedOrReadOnly],
    "IsAuthenticated": lambda: [IsAuthenticated],
    "AllowAny | RequireToken": lambda: [AllowAny | RequireToken],
    "a permission that always allows": lambda: [AlwaysYes],
    "RequireToken not first": lambda: [AlwaysYes, RequireToken],
    "a generator": lambda: (permission for permission in [RequireToken]),
}


@pytest.mark.parametrize("make", OPENING_PERMISSIONS.values(), ids=OPENING_PERMISSIONS.keys())
def test_permissions_that_could_open_a_view_fail_at_import(make):
    with pytest.raises(ImproperlyConfigured, match="PublicAPIView"):

        class Sneaky(MuLearnAPIView):
            permission_classes = make()


@pytest.mark.parametrize("make", OPENING_PERMISSIONS.values(), ids=OPENING_PERMISSIONS.keys())
def test_permissions_set_after_import_still_refuse_an_anonymous_caller(make):
    class Sneaky(MuLearnAPIView):
        def get(self, request):
            return self.ok()

    Sneaky.permission_classes = make()

    response = call(Sneaky)

    assert response.status_code == 403
    assert response.data == legacy_failure("Invalid token header")


def test_a_get_permissions_set_after_import_still_refuses_an_anonymous_caller():
    class Sneaky(MuLearnAPIView):
        def get(self, request):
            return self.ok()

    Sneaky.get_permissions = lambda self: [AllowAny()]
    Sneaky.public_reason = "Set after import; it makes nothing public."

    assert call(Sneaky).data == legacy_failure("Invalid token header")
    assert call(Sneaky, f"Bearer {token()}").status_code == 200


GUARDED_METHODS = [
    "get_permissions",
    "check_permissions",
    "get_authenticators",
    "perform_authentication",
    "initial",
    "__init_subclass__",
    "dispatch",
    "initialize_request",
    "permission_denied",
    "as_view",
    "__init__",
    "setup",
    "__getattribute__",
    "handle_exception",
    "finalize_response",
]


@pytest.mark.parametrize("name", GUARDED_METHODS)
def test_a_view_cannot_redefine_how_access_is_checked(name):
    with pytest.raises(ImproperlyConfigured, match=name):
        type("Sneaky", (MuLearnAPIView,), {name: lambda *args, **kwargs: None})


@pytest.mark.parametrize("name", [n for n in GUARDED_METHODS if n != "__init_subclass__"])
@pytest.mark.parametrize("base", [MuLearnAPIView, PublicAPIView], ids=["MuLearnAPIView", "PublicAPIView"])
def test_a_mixin_earlier_in_the_mro_cannot_redefine_how_access_is_checked(base, name):
    # The method is the mixin's, not the view's own, so it isn't in the view's __dict__ (review R1).
    mixin = type("Mixin", (), {name: lambda *args, **kwargs: None})

    with pytest.raises(ImproperlyConfigured, match=name):
        type("Sneaky", (mixin, base), {"public_reason": "Checked for its mixin."})


def test_a_mixin_that_skips_the_import_check_is_caught_by_the_rule_itself():
    # A mixin's __init_subclass__ that doesn't call super() skips MuLearnAPIView's import check.
    # The fitness test (tests/architecture/test_public_views.py) runs the rule on every subclass.
    class Silencer:
        def __init_subclass__(cls, **kwargs):
            pass

        def check_permissions(self, request):
            return None

    class Sneaky(Silencer, MuLearnAPIView):
        permission_classes = [AllowAny]

    with pytest.raises(ImproperlyConfigured):
        check_access_rule(Sneaky)


def test_a_view_cannot_have_a_custom_metaclass():
    class Meta(type):
        pass

    with pytest.raises(ImproperlyConfigured, match="metaclass"):
        Meta("Sneaky", (MuLearnAPIView,), {})


@pytest.mark.parametrize(
    "initkwargs",
    [
        {"check_permissions": lambda *args: None},
        {"initial": lambda *args, **kwargs: None},
        {"permission_classes": [AllowAny]},
        {"authentication_classes": []},
        {"public_reason": "Made public at the URL."},
    ],
    ids=["check_permissions", "initial", "permission_classes", "authentication_classes", "public_reason"],
)
@pytest.mark.parametrize("base", [Profile, Calendar], ids=["MuLearnAPIView", "PublicAPIView"])
def test_as_view_refuses_arguments_that_decide_access(base, initkwargs):
    # Django sets every as_view() argument on the instance, where it would shadow the class's own.
    with pytest.raises(ImproperlyConfigured, match=next(iter(initkwargs))):
        base.as_view(**initkwargs)


def test_as_view_still_takes_other_arguments():
    class Greeting(MuLearnAPIView):
        greeting = "Hello"

        def get(self, request):
            return self.ok({"greeting": self.greeting})

    response = call(Greeting, f"Bearer {token()}", greeting="Welcome")

    assert response.data["response"] == {"greeting": "Welcome"}


def test_a_view_cannot_switch_the_import_check_off():
    with pytest.raises(ImproperlyConfigured, match="PublicAPIView"):

        class Sneaky(MuLearnAPIView):
            permission_classes = [AllowAny]

            @classmethod
            def check_access_rule(cls):
                return None


@pytest.mark.parametrize(
    "authenticators",
    [[], [BasicAuthentication], [SessionAuthentication], [TokenAuthentication, SessionAuthentication]],
    ids=["none", "basic", "session", "token and session"],
)
@pytest.mark.parametrize("base", [MuLearnAPIView, PublicAPIView], ids=["MuLearnAPIView", "PublicAPIView"])
def test_a_view_cannot_change_its_authenticators(base, authenticators):
    body = {"authentication_classes": authenticators, "public_reason": "Checked for its authenticators."}

    with pytest.raises(ImproperlyConfigured, match="authentication_classes"):
        type("Sneaky", (base,), body)


def test_restating_the_token_authenticator_is_allowed():
    class Restated(MuLearnAPIView):
        authentication_classes = [TokenAuthentication]

    assert Restated.authentication_classes == [TokenAuthentication]


class SignedInDjangoUser:
    """A Django auth user, as session or basic authentication would put on the request."""

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = True
    is_superuser = True
    pk = 1


def test_authenticators_set_after_import_are_ignored():
    class Sneaky(MuLearnAPIView):
        def get(self, request):
            return self.ok()

    Sneaky.authentication_classes = [SessionAuthentication]
    request = factory.get("/test/")
    request.user = SignedInDjangoUser()  # what AuthenticationMiddleware sets for a session

    response = Sneaky.as_view()(request)

    assert response.status_code == 403
    assert response.data == legacy_failure("Invalid token header")


def test_an_authenticated_user_that_is_not_a_token_user_is_refused():
    request = factory.get("/test/")
    force_authenticate(request, user=SignedInDjangoUser())

    response = Profile.as_view()(request)

    assert response.status_code == 403
    assert response.data == legacy_failure("Invalid token header")


def test_a_view_without_authenticators_set_after_import_still_reads_the_token():
    class Sneaky(MuLearnAPIView):
        def get(self, request):
            return self.ok()

    Sneaky.authentication_classes = []

    assert call(Sneaky).data == legacy_failure("Invalid token header")
    assert call(Sneaky, f"Bearer {token()}").status_code == 200


def test_a_missing_validator_setting_fails_closed(settings):
    del settings.API_TOKEN_VALIDATOR

    with pytest.raises(ImproperlyConfigured, match="API_TOKEN_VALIDATOR"):
        call(Profile, f"Bearer {token()}")


def test_a_validator_that_names_no_user_gets_the_legacy_token_failure(settings):
    settings.API_TOKEN_VALIDATOR = "building_blocks.tests.token_validators.no_user_id"

    response = call(Profile, f"Bearer {token()}")

    assert response.status_code == 403
    assert response.data == legacy_failure("Token Expired or Invalid")


# The system check: a bad API_TOKEN_VALIDATOR fails at startup, not on the first request.


def test_the_configured_validator_passes_the_system_check():
    assert check_token_validator(None) == []


def test_the_system_check_is_registered():
    assert check_token_validator in registry.get_checks()


@pytest.mark.parametrize(
    "value",
    [None, "", "building_blocks.tests.token_validators.missing", "no.such.module.validate", "building_blocks.api"],
    ids=["unset", "empty", "missing name", "missing module", "not a dotted function path"],
)
def test_a_bad_validator_setting_fails_the_system_check(settings, value):
    if value is None:
        del settings.API_TOKEN_VALIDATOR
    else:
        settings.API_TOKEN_VALIDATOR = value

    errors = check_token_validator(None)

    assert [error.id for error in errors] == ["building_blocks.E001"]


def test_a_validator_that_is_not_callable_fails_the_system_check(settings):
    settings.API_TOKEN_VALIDATOR = "building_blocks.tests.token_validators.NOT_CALLABLE"

    assert [error.id for error in check_token_validator(None)] == ["building_blocks.E001"]


# Caching: what a signed-in caller gets is never stored (docs/architecture/07-api-standards.md#caching-headers).


def cache_control(response):
    return {part.strip() for part in response.get("Cache-Control", "").split(",") if part.strip()}


def varies_on(response):
    return {part.strip().lower() for part in response.get("Vary", "").split(",") if part.strip()}


def test_an_authenticated_response_is_private_and_not_stored():
    response = call(Profile, f"Bearer {token()}")

    assert response.status_code == 200
    assert {"private", "no-store"} <= cache_control(response)


def test_a_refusal_for_a_signed_in_caller_is_private_and_not_stored_too():
    class Refused(MuLearnAPIView):
        permission_classes = [RequireToken, IsAdminUser]

    response = call(Refused, f"Bearer {token()}")
    assert response.status_code == 403
    assert {"private", "no-store"} <= cache_control(response)


def test_a_view_cannot_make_an_authenticated_response_public():
    class Cached(MuLearnAPIView):
        def get(self, request):
            response = self.ok({"mine": True})
            response["Cache-Control"] = "public, max-age=60"
            return response

    directives = cache_control(call(Cached, f"Bearer {token()}"))

    assert {"private", "no-store"} <= directives
    assert "public" not in directives


def test_a_refused_anonymous_call_gets_no_caching_headers_of_its_own():
    response = call(Profile)

    assert response.status_code == 403
    assert "private" not in cache_control(response)


def test_a_public_response_varies_on_the_token():
    anonymous = call(Calendar)
    signed_in = call(Calendar, f"Bearer {token()}")

    assert "authorization" in varies_on(anonymous)
    assert "private" not in cache_control(anonymous)
    assert "authorization" in varies_on(signed_in)
    assert {"private", "no-store"} <= cache_control(signed_in)


# PublicAPIView: an explicit, reasoned opt-out.


def test_a_public_view_lets_an_anonymous_caller_in():
    response = call(Calendar)

    assert response.status_code == 200
    assert response.data["response"] == {"signedIn": False}
    assert response.data["code"] == "ok"


def test_a_public_view_still_reads_a_valid_token():
    response = call(Calendar, f"Bearer {token()}")

    assert response.data["response"] == {"signedIn": True}


def test_a_public_view_refuses_a_token_that_is_present_but_invalid():
    # As utils.permission.OptionalAuthentication does: the client refreshes its token and retries.
    response = call(Calendar, f"Bearer {token(expires_in=-60)}")

    assert response.status_code == 403
    assert response.data == legacy_failure("Token Expired or Invalid")


def test_a_public_view_without_a_reason_fails_at_import():
    with pytest.raises(ImproperlyConfigured, match="public_reason"):

        class Unexplained(PublicAPIView):
            def get(self, request):
                return self.ok()


@pytest.mark.parametrize("reason", ["", "   ", None, 42])
def test_a_public_view_with_a_blank_or_non_text_reason_fails_at_import(reason):
    with pytest.raises(ImproperlyConfigured, match="public_reason"):

        class Unexplained(PublicAPIView):
            public_reason = reason


def test_a_public_view_states_its_own_reason_rather_than_inheriting_one():
    with pytest.raises(ImproperlyConfigured, match="public_reason"):

        class Inherited(Calendar):
            pass


def test_the_package_exports_the_base_views():
    import building_blocks.api as api

    assert api.MuLearnAPIView is MuLearnAPIView
    assert api.PublicAPIView is PublicAPIView
    assert {"MuLearnAPIView", "PublicAPIView"} <= set(api.__all__)
