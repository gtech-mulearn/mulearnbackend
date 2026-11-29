"""MuLearnAPIView and PublicAPIView (issue 0026, docs/architecture/04-module-rules.md#authorization).

These tests use the configured token validator (settings.API_TOKEN_VALIDATOR, the legacy one) with
real tokens, so they check the behaviour clients see. tests/test_token_failure_parity.py compares the
failures with a legacy view's, case by case.
"""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.test import APIRequestFactory

from building_blocks.api import MuLearnAPIView, PublicAPIView
from building_blocks.api.authentication import RequireToken, TokenAuthentication, TokenUser
from building_blocks.observability import context

factory = APIRequestFactory()
USER_ID = "0b6e4c1e-2f0a-4c8e-9a51-0c2e1b7f4d10"
REQUEST_ID = "req_0123456789abcdef0123456789abcdef"


def token(*, user_id=USER_ID, expires_in=3600, key=None, **extra):
    expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    payload = {"id": user_id, "muid": "asha@mulearn", "roles": [], "expiry": expiry.strftime("%Y-%m-%d %H:%M:%S%z")}
    payload.update(extra)
    return jwt.encode(payload, key or settings.SECRET_KEY, algorithm="HS256")


def call(view_class, authorization=None, method="get"):
    extra = {} if authorization is None else {"HTTP_AUTHORIZATION": authorization}
    request_token = context.request_id.set(REQUEST_ID)
    user_token = context.user_id.set(None)
    try:
        return view_class.as_view()(getattr(factory, method)("/test/", **extra))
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


@pytest.mark.parametrize("permissions", [[], (), [AllowAny], [RequireToken, AllowAny]])
def test_a_view_cannot_become_public_except_through_public_api_view(permissions):
    with pytest.raises(ImproperlyConfigured, match="PublicAPIView"):

        class Sneaky(MuLearnAPIView):
            permission_classes = permissions


def test_a_view_without_authentication_classes_still_refuses_anonymous_callers():
    class NoAuthenticators(MuLearnAPIView):
        authentication_classes = []

        def get(self, request):
            return self.ok()

    assert call(NoAuthenticators).data == legacy_failure("Invalid token header")
    # A valid token is never read without an authenticator, so the call is refused, not let through.
    refused = call(NoAuthenticators, f"Bearer {token()}")
    assert (refused.status_code, refused.data["code"]) == (403, "forbidden")


def test_a_missing_validator_setting_fails_closed(settings):
    del settings.API_TOKEN_VALIDATOR

    with pytest.raises(ImproperlyConfigured, match="API_TOKEN_VALIDATOR"):
        call(Profile, f"Bearer {token()}")


def test_a_validator_that_names_no_user_authenticates_nobody(settings):
    settings.API_TOKEN_VALIDATOR = "building_blocks.tests.token_validators.no_user_id"

    response = call(Profile, f"Bearer {token()}")

    assert response.status_code == 401
    assert response.data["hasError"] is True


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
