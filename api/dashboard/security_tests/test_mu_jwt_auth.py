"""Security audit P1.1 (H1, H15, C2): one full token check, wherever a main
token is read.

Before, JWTUtils.fetch_user_id / fetch_muid checked only the signature. Views
that authenticated through them alone (no permission class) accepted expired
access tokens forever and 7-day refresh tokens as access tokens, and a missing
header was a 500. Now every reader goes through authenticated_payload():
header -> signature -> claims (id, expiry) -> token family -> account state.

No database: pytest-django blocks queries, so a view whose body ran (on the old
code) fails instead of returning the token refusal. The account lookup is
stubbed "active" by the root conftest; tests here patch it to other states.
The real lookup is tested in utils/tests/test_account_check.py.
"""
import logging
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt
import pytest
from django.db import OperationalError
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from mulearnbackend.settings import SECRET_KEY
from utils import permission
from utils.exception import UnauthorizedAccessException
from utils.launchpad_permission import (
    LaunchpadJWTUtils,
    MainOrLaunchpadJWTAuthentication,
)
from utils.permission import (
    CustomizePermission,
    JWTUtils,
    MuJWTAuthentication,
    OptionalAuthentication,
    TokenPrincipal,
    authenticated_payload,
)

factory = APIRequestFactory()
USER_ID = "8f6a4d3e-1c2b-4a5d-9e8f-7a6b5c4d3e2f"
FMT = "%Y-%m-%d %H:%M:%S%z"


def _expiry(delta):
    return (datetime.now(timezone.utc) + delta).strftime(FMT)


def sign(payload, key=SECRET_KEY, algorithm="HS256"):
    return jwt.encode(payload, key, algorithm=algorithm)


def main_payload(**overrides):
    payload = {
        "id": USER_ID,
        "muid": "anu@mulearn",
        "roles": ["Student"],
        "expiry": _expiry(timedelta(minutes=15)),
        "tokenType": "access",
        "iat": int(datetime.now(timezone.utc).timestamp()),
    }
    payload.update(overrides)
    return {k: v for k, v in payload.items() if v is not _DROP}


_DROP = object()

VALID = sign(main_payload())

# Every token a main route must refuse, with the reason it is refused.
BAD_TOKENS = {
    "expired_1s": sign(main_payload(expiry=_expiry(timedelta(seconds=-1)))),
    "expired_months": sign(main_payload(expiry=_expiry(timedelta(days=-120)))),
    "refresh": sign(main_payload(tokenType="refresh", expiry=_expiry(timedelta(days=7)))),
    "no_token_type": sign(main_payload(tokenType=_DROP)),
    "launchpad_company": sign(main_payload(user_type="company")),
    "launchpad_recruiter": sign(main_payload(user_type="recruiter")),
    "google_signup": sign({
        "email": "anu@example.com", "tokenType": "google_signup",
        "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
    }),
    "no_expiry": sign(main_payload(expiry=_DROP)),
    "malformed_expiry": sign(main_payload(expiry="tomorrow")),
    "naive_expiry": sign(main_payload(
        expiry=(datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S"))),
    "numeric_expiry": sign(main_payload(expiry=4102444800)),
    "std_exp_in_past": sign(main_payload(
        exp=int((datetime.now(timezone.utc) - timedelta(minutes=1)).timestamp()))),
    "no_id": sign(main_payload(id=_DROP)),
    "blank_id": sign(main_payload(id="  ")),
    "numeric_id": sign(main_payload(id=42)),
    "list_id": sign(main_payload(id=[USER_ID])),
    "forged_key": sign(main_payload(), key="not-the-secret-key-at-all-0123456789"),
    "hs512": sign(main_payload(), algorithm="HS512"),
    "alg_none": jwt.encode(main_payload(), None, algorithm="none"),
    "garbage": "not.a.jwt",
    "truncated": VALID[:-6],
}

TOKEN_INVALID = "Token Expired or Invalid"
INVALID_HEADER = "Invalid token header"
EMPTY_TOKEN = "Empty Token"

# Authorization header values (raw) that are not a usable Bearer token, and
# the message each gets (header problems keep the API's existing texts).
BAD_HEADERS = {
    "bearer_only": ("Bearer", EMPTY_TOKEN),
    "bearer_space": ("Bearer ", EMPTY_TOKEN),
    "lowercase_scheme": (f"bearer {VALID}", INVALID_HEADER),
    "other_scheme": (f"Token {VALID}", INVALID_HEADER),
    "glued_scheme": (f"Bearer{VALID}", INVALID_HEADER),
    "extra_part": (f"Bearer {VALID} extra", TOKEN_INVALID),
    "basic": ("Basic dXNlcjpwYXNz", INVALID_HEADER),
}


def request_with(header=None, method="get", data=None, raw=None):
    extra = {}
    if raw is not None:
        extra["HTTP_AUTHORIZATION"] = raw
    elif header is not None:
        extra["HTTP_AUTHORIZATION"] = header
    build = getattr(factory, method)
    if method == "get":
        return build("/x/", **extra)
    return build("/x/", data or {}, format="json", **extra)


def bearer(token):
    return f"Bearer {token}"


def assert_token_refusal(exc_info, message=TOKEN_INVALID):
    detail = exc_info.value.detail
    assert exc_info.value.status_code == 403
    assert detail["statusCode"] == 1000
    assert detail["message"]["general"] == [message]


def _body(response):
    data = getattr(response, "data", None)
    if data is None:
        try:
            data = response.json()
        except Exception:
            data = {}
    return data if isinstance(data, dict) else {}


def assert_refusal_response(response, message=TOKEN_INVALID):
    body = _body(response)
    assert response.status_code == 403, (response.status_code, body)
    assert body["statusCode"] == 1000
    assert body["message"]["general"] == [message]


@pytest.fixture
def account_state(monkeypatch):
    """Set what the account lookup answers (the conftest default is "active")."""
    calls = []

    def set_state(state):
        def lookup(user_id):
            calls.append(user_id)
            if isinstance(state, Exception):
                raise state
            return state
        monkeypatch.setattr(permission, "user_account_state", lookup)
        return calls

    return set_state


# ------------------------------------------------------------- the core check

def test_valid_access_token_is_accepted():
    payload = authenticated_payload(request_with(bearer(VALID)))
    assert payload["id"] == USER_ID
    assert payload["muid"] == "anu@mulearn"


def test_extra_spaces_around_the_token_are_accepted():
    assert authenticated_payload(request_with(f"Bearer   {VALID}  "))["id"] == USER_ID


@pytest.mark.parametrize("name", BAD_TOKENS)
def test_bad_token_is_refused(name):
    with pytest.raises(UnauthorizedAccessException) as exc:
        authenticated_payload(request_with(bearer(BAD_TOKENS[name])))
    assert_token_refusal(exc)


@pytest.mark.parametrize("name", BAD_HEADERS)
def test_bad_header_is_refused(name):
    with pytest.raises(UnauthorizedAccessException) as exc:
        authenticated_payload(request_with(raw=BAD_HEADERS[name][0]))
    assert_token_refusal(exc, BAD_HEADERS[name][1])


def test_missing_header_is_refused():
    with pytest.raises(UnauthorizedAccessException) as exc:
        authenticated_payload(request_with())
    assert_token_refusal(exc, INVALID_HEADER)


@pytest.mark.parametrize("raw", [b"Bearer \xff\xfe", b"\xc3\x28", "Bearer été".encode("latin-1")])
def test_unreadable_header_is_refused_not_500(raw):
    req = factory.get("/x/")
    req.META["HTTP_AUTHORIZATION"] = raw
    with pytest.raises(UnauthorizedAccessException) as exc:
        authenticated_payload(req)
    assert_token_refusal(exc)


@pytest.mark.parametrize("state", ["suspended", "missing"])
def test_suspended_or_deleted_user_is_refused(account_state, state):
    account_state(state)
    with pytest.raises(UnauthorizedAccessException) as exc:
        authenticated_payload(request_with(bearer(VALID)))
    assert_token_refusal(exc)


def test_unknown_account_state_value_is_refused(account_state):
    account_state("weird")
    with pytest.raises(UnauthorizedAccessException):
        authenticated_payload(request_with(bearer(VALID)))


def test_account_is_not_looked_up_for_tokens_refused_earlier(account_state):
    calls = account_state("active")
    for token in BAD_TOKENS.values():
        with pytest.raises(UnauthorizedAccessException):
            authenticated_payload(request_with(bearer(token)))
    assert calls == []


def test_database_outage_is_not_reported_as_a_bad_token(account_state):
    account_state(OperationalError("db down"))
    with pytest.raises(OperationalError):
        authenticated_payload(request_with(bearer(VALID)))


def test_database_outage_on_a_protected_view_is_a_500_not_a_logout(account_state):
    account_state(OperationalError("db down"))

    class Protected(APIView):
        permission_classes = [CustomizePermission]

        def get(self, request):
            return Response({"ok": True})

    response = Protected.as_view()(request_with(bearer(VALID)))
    assert response.status_code == 500
    assert response.data["statusCode"] == 500


# ------------------------------------------------------------- per-request memo

def test_one_check_per_request(account_state):
    calls = account_state("active")
    req = request_with(bearer(VALID))
    with mock.patch.object(permission.jwt, "decode", wraps=jwt.decode) as decode:
        JWTUtils.is_jwt_authenticated(req)
        JWTUtils.fetch_user_id(req)
        JWTUtils.fetch_muid(req)
        JWTUtils.is_logged_in(req)
    assert decode.call_count == 1
    assert calls == [USER_ID]


def test_a_refused_token_is_not_remembered(account_state):
    req = request_with(bearer(VALID))
    account_state("suspended")
    with pytest.raises(UnauthorizedAccessException):
        authenticated_payload(req)
    account_state("active")
    assert authenticated_payload(req)["id"] == USER_ID


def test_a_changed_header_is_checked_again():
    req = request_with(bearer(VALID))
    assert authenticated_payload(req)["id"] == USER_ID
    req.META["HTTP_AUTHORIZATION"] = bearer(BAD_TOKENS["refresh"])
    with pytest.raises(UnauthorizedAccessException):
        authenticated_payload(req)


def test_launchpad_signature_cache_never_counts_as_a_checked_main_token():
    """Launchpad's fetch_* keep a signature-only payload on the request. The
    main check must not read it back as an approved token."""
    lp = BAD_TOKENS["launchpad_company"]
    req = request_with(bearer(lp))
    assert LaunchpadJWTUtils.fetch_user_type(req) == "company"
    with pytest.raises(UnauthorizedAccessException):
        JWTUtils.fetch_user_id(req)

    expired = BAD_TOKENS["expired_months"]
    req = request_with(bearer(expired))
    LaunchpadJWTUtils.fetch_user_id(req)  # signature only, by design
    with pytest.raises(UnauthorizedAccessException):
        JWTUtils.fetch_user_id(req)


# ------------------------------------------------------------- JWTUtils helpers

@pytest.mark.parametrize("name", list(BAD_TOKENS))
def test_fetch_helpers_refuse_bad_tokens(name):
    req = request_with(bearer(BAD_TOKENS[name]))
    for helper in (JWTUtils.fetch_user_id, JWTUtils.fetch_muid, JWTUtils.is_jwt_authenticated):
        with pytest.raises(UnauthorizedAccessException) as exc:
            helper(req)
        assert_token_refusal(exc)
    assert JWTUtils.is_logged_in(req) is False


def test_fetch_helpers_without_a_header_refuse_instead_of_crashing():
    req = request_with()
    for helper in (JWTUtils.fetch_user_id, JWTUtils.fetch_muid):
        with pytest.raises(UnauthorizedAccessException) as exc:
            helper(req)
        assert_token_refusal(exc, INVALID_HEADER)
    assert JWTUtils.is_logged_in(req) is False


def test_fetch_helpers_return_the_token_identity():
    req = request_with(bearer(VALID))
    assert JWTUtils.fetch_user_id(req) == USER_ID
    assert JWTUtils.fetch_muid(req) == "anu@mulearn"
    assert JWTUtils.is_jwt_authenticated(req) == (None, authenticated_payload(req))
    assert JWTUtils.is_logged_in(req) is True


@pytest.mark.parametrize("muid", [_DROP, None, ""])
def test_fetch_muid_without_muid_is_refused_not_500(muid):
    req = request_with(bearer(sign(main_payload(muid=muid))))
    assert JWTUtils.fetch_user_id(req) == USER_ID
    with pytest.raises(UnauthorizedAccessException) as exc:
        JWTUtils.fetch_muid(req)
    assert_token_refusal(exc)


def test_suspended_user_is_not_logged_in(account_state):
    account_state("suspended")
    assert JWTUtils.is_logged_in(request_with(bearer(VALID))) is False


# ------------------------------------------------------------- logging

def test_refusals_are_logged_without_the_token(caplog):
    caplog.set_level(logging.INFO, logger="security")
    authenticated = BAD_TOKENS["expired_months"]
    with pytest.raises(UnauthorizedAccessException):
        authenticated_payload(request_with(bearer(authenticated)))
    with pytest.raises(UnauthorizedAccessException):
        authenticated_payload(request_with(bearer(BAD_TOKENS["forged_key"])))
    text = caplog.text
    assert "token_rejected reason=expired" in text
    assert "token_rejected reason=bad_signature" in text
    assert authenticated not in text and BAD_TOKENS["forged_key"] not in text


def test_anonymous_calls_are_not_logged(caplog):
    caplog.set_level(logging.INFO, logger="security")
    assert JWTUtils.is_logged_in(request_with()) is False
    assert "token_rejected" not in caplog.text


def test_suspension_refusal_is_logged(caplog, account_state):
    account_state("suspended")
    caplog.set_level(logging.INFO, logger="security")
    with pytest.raises(UnauthorizedAccessException):
        authenticated_payload(request_with(bearer(VALID)))
    assert f"token_rejected reason=account_suspended user_id={USER_ID}" in caplog.text


# ------------------------------------------------------------- auth classes

class PermView(APIView):
    permission_classes = [CustomizePermission]

    def get(self, request):
        return Response({"ok": True})


class OptionalView(APIView):
    authentication_classes = [OptionalAuthentication]

    def get(self, request):
        return Response({"logged_in": JWTUtils.is_logged_in(request)})


class EitherView(APIView):
    authentication_classes = [MainOrLaunchpadJWTAuthentication]

    def get(self, request):
        return Response({"ok": True})


class MuAuthView(APIView):
    authentication_classes = [MuJWTAuthentication]

    def get(self, request):
        user = request.user
        return Response({
            "principal": isinstance(user, TokenPrincipal),
            "id": getattr(user, "id", None),
            "muid": getattr(user, "muid", None),
            "auth_id": request.auth.get("id") if request.auth else None,
            "authenticated": bool(getattr(user, "is_authenticated", False)),
        })


class MuAuthRequiredView(MuAuthView):
    permission_classes = [IsAuthenticated]


@pytest.mark.parametrize("view", [PermView, OptionalView, EitherView, MuAuthView],
                         ids=lambda v: v.__name__)
@pytest.mark.parametrize("name", ["expired_months", "refresh", "forged_key", "no_expiry"])
def test_auth_classes_refuse_bad_tokens(view, name):
    assert_refusal_response(view.as_view()(request_with(bearer(BAD_TOKENS[name]))))


@pytest.mark.parametrize("view", [PermView, OptionalView, EitherView, MuAuthView],
                         ids=lambda v: v.__name__)
def test_auth_classes_refuse_suspended_users(view, account_state):
    account_state("suspended")
    assert_refusal_response(view.as_view()(request_with(bearer(VALID))))


@pytest.mark.parametrize("view", [PermView, OptionalView, EitherView, MuAuthView],
                         ids=lambda v: v.__name__)
def test_auth_classes_accept_valid_tokens(view):
    assert view.as_view()(request_with(bearer(VALID))).status_code == 200


def test_optional_and_mu_auth_allow_anonymous():
    assert OptionalView.as_view()(request_with()).data == {"logged_in": False}
    response = MuAuthView.as_view()(request_with())
    assert response.status_code == 200
    assert response.data["principal"] is False
    assert response.data["authenticated"] is False


def test_mu_auth_sets_principal_and_payload():
    data = MuAuthView.as_view()(request_with(bearer(VALID))).data
    assert data == {"principal": True, "id": USER_ID, "muid": "anu@mulearn",
                    "auth_id": USER_ID, "authenticated": True}


def test_mu_auth_with_is_authenticated_refuses_anonymous():
    response = MuAuthRequiredView.as_view()(request_with())
    assert response.status_code in (401, 403)
    assert MuAuthRequiredView.as_view()(request_with(bearer(VALID))).status_code == 200


def test_permission_view_without_header_is_refused_not_500():
    assert_refusal_response(PermView.as_view()(request_with()), INVALID_HEADER)


def test_launchpad_tokens_still_work_on_launchpad_side_of_either_view():
    for name in ("launchpad_company", "launchpad_recruiter"):
        assert EitherView.as_view()(request_with(bearer(BAD_TOKENS[name]))).status_code == 200


@pytest.mark.parametrize("raw", ["Bearer", f"Token {VALID}", "Bearer not.a.jwt"])
def test_launchpad_fetch_helpers_refuse_bad_headers_not_500(raw):
    req = request_with(raw=raw)
    with pytest.raises(UnauthorizedAccessException):
        LaunchpadJWTUtils.fetch_user_id(req)


def test_launchpad_fetch_helpers_without_header_refuse_not_500():
    with pytest.raises(UnauthorizedAccessException):
        LaunchpadJWTUtils.fetch_user_type(request_with())


# ------------------------------------------------------------- serializers

class _UsesCallerId(serializers.Serializer):
    name = serializers.CharField()

    def validate_name(self, value):
        JWTUtils.fetch_user_id(self.context["request"])
        return value


def test_refusal_inside_a_serializer_is_a_validation_error_not_500():
    s = _UsesCallerId(data={"name": "x"},
                      context={"request": request_with(bearer(BAD_TOKENS["refresh"]))})
    assert s.is_valid() is False
    assert "name" in s.errors
    ok = _UsesCallerId(data={"name": "x"}, context={"request": request_with(bearer(VALID))})
    assert ok.is_valid() is True


# ------------------------------------------------------------- "anonymous" fallbacks

def _fallback_helpers():
    from api.calendar.dashboard_calendar_view import _get_viewer_id as calendar_viewer
    from api.dashboard.events.public_views import _get_viewer_id as events_public_viewer
    from api.dashboard.events.scoped_views import _viewer_id as events_scoped_viewer
    from api.muComics.comment.comment_views import _get_user_id_or_none as comics_viewer
    from utils.meeting_links import _viewer_id as meeting_viewer

    return {
        "calendar": calendar_viewer,
        "events_public": events_public_viewer,
        "events_scoped": events_scoped_viewer,
        "comics": comics_viewer,
        "meeting_links": meeting_viewer,
    }


@pytest.mark.parametrize("helper", list(_fallback_helpers()))
@pytest.mark.parametrize("name", ["expired_months", "refresh", "launchpad_company", "forged_key"])
def test_anonymous_fallbacks_treat_bad_tokens_as_anonymous(helper, name):
    assert _fallback_helpers()[helper](request_with(bearer(BAD_TOKENS[name]))) is None


@pytest.mark.parametrize("helper", list(_fallback_helpers()))
def test_anonymous_fallbacks_treat_suspended_users_as_anonymous(helper, account_state):
    account_state("suspended")
    assert _fallback_helpers()[helper](request_with(bearer(VALID))) is None


@pytest.mark.parametrize("helper", list(_fallback_helpers()))
def test_anonymous_fallbacks_still_see_valid_users(helper):
    assert _fallback_helpers()[helper](request_with(bearer(VALID))) == USER_ID


@pytest.mark.parametrize("name", ["expired_months", "refresh"])
def test_mentor_persona_fallback_treats_bad_tokens_as_anonymous(name):
    from utils.mentor_permissions import _get_persona_context

    assert _get_persona_context(request_with(bearer(BAD_TOKENS[name]))) is None


# ------------------------------------------------------------- the views (H1)
#
# Views that read the caller from the token with no permission class or role
# decorator, called through the real URL and middleware. (method, path, body)
#
# On dev @ ea81f896 the first five authenticated ONLY through JWTUtils.fetch_*,
# so they accepted expired and refresh tokens. The rest called
# is_jwt_authenticated first and are kept as regressions (and for the
# suspension check, which no view had). The old api/dashboard/lc views did the
# same as the first five, but their URLs are commented out in
# api/dashboard/urls.py; fetch_* now protects them too if they come back.

H1_VIEWS = [
    ("patch", "/api/v1/dashboard/college/change-college/", {"org_id": "o1"}),
    ("post", "/api/v1/dashboard/user/organization/", {"org_id": "o1"}),
    ("get", "/api/v1/dashboard/user/organization/list/", None),
    ("post", "/api/v1/integrations/wadhwani/course-enroll-status/", {"Client-Auth-Token": "t"}),
    ("post", "/api/v1/integrations/wadhwani/course-quiz-data/", {"Client-Auth-Token": "t", "course_id": "c"}),
    # already checked the token first:
    ("get", "/api/v1/dashboard/learningcircle/meeting/list/", None),
    ("get", "/api/v1/dashboard/profile/user-log/", None),
    ("get", "/api/v1/dashboard/profile/get-user-levels/", None),
    ("get", "/api/v1/dashboard/profile/socials/", None),
    ("get", "/api/v1/dashboard/profile/user-profile/", None),
    ("get", "/api/v1/register/connect-discord/", None),
]


def _call(spec, header):
    from rest_framework.test import APIClient

    method, path, body = spec
    client = APIClient()
    if header is not None:
        client.credentials(HTTP_AUTHORIZATION=header)
    call = getattr(client, method)
    if method == "get":
        return call(path)
    return call(path, body or {}, format="json")


def _id(spec):
    return f"{spec[0].upper()} {spec[1]}"


@pytest.mark.parametrize("spec", H1_VIEWS, ids=_id)
@pytest.mark.parametrize("name", ["expired_months", "refresh", "launchpad_company", "no_expiry"])
def test_H1_view_refuses_bad_token(spec, name):
    assert_refusal_response(_call(spec, bearer(BAD_TOKENS[name])))


@pytest.mark.parametrize("spec", H1_VIEWS, ids=_id)
def test_H1_view_refuses_missing_token_not_500(spec):
    assert_refusal_response(_call(spec, None), INVALID_HEADER)


@pytest.mark.parametrize("spec", H1_VIEWS, ids=_id)
def test_H15_view_refuses_suspended_user(spec, account_state):
    account_state("suspended")
    assert_refusal_response(_call(spec, bearer(VALID)))


@pytest.mark.parametrize("spec", H1_VIEWS, ids=_id)
def test_H1_view_lets_a_valid_token_through(spec):
    """A valid token passes the check: the view body runs (and then hits the
    blocked test database, so the result is not the token refusal)."""
    response = _call(spec, bearer(VALID))
    refused = response.status_code == 403 and _body(response).get("statusCode") == 1000
    assert not refused
