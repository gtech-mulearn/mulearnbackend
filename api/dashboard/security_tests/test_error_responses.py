"""Security audit P1.4 (R7): one error envelope, correct status codes, and no
internal exception text in responses.

Before: permission refusals were 400; DRF errors came back as {"detail": ...}
outside the envelope; an unexpected exception gave Django's HTML 500 page;
and ~30 handlers sent str(e) (SQL, internal hosts, file paths, library text)
to the client.

No database is used.
"""
import logging
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt
import pytest
import requests
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.http import Http404
from rest_framework import exceptions, serializers
from rest_framework.test import APIRequestFactory
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from api.dashboard.error_log.log_helper import logHandler
from mulearnbackend.settings import SECRET_KEY
from utils import permission as perm
from utils import exception as exc_module
from utils.exception import CustomException, UnauthorizedAccessException
from utils.response import CustomResponse
from utils.types import RoleType

factory = APIRequestFactory()

GENERIC_ERROR_MESSAGE = "Something went wrong. Please try again."
SECRET_TEXT = "SELECT password FROM user WHERE id='u1' -- db01.internal:3306"
USER_ID = "user-1"


def token(roles=("Student",), expires_in=timedelta(minutes=15), **extra):
    expiry = (datetime.now(timezone.utc) + expires_in).strftime("%Y-%m-%d %H:%M:%S%z")
    payload = {"id": USER_ID, "muid": "u@mulearn", "roles": list(roles),
               "expiry": expiry, "tokenType": "access", **extra}
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def run(view_cls, method="get", auth=None, data=None, **kwargs):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {auth}"} if auth else {}
    request = getattr(factory, method)("/x/", data or {}, format="json", **headers)
    return view_cls.as_view()(request, **kwargs)


def raising(exc, **attrs):
    class View(APIView):
        authentication_classes = []
        permission_classes = []

        def get(self, request):
            raise exc

    for key, value in attrs.items():
        setattr(View, key, value)
    return View


def assert_envelope(response, status_code, general=None):
    assert response.status_code == status_code
    data = response.data
    assert set(data) == {"hasError", "statusCode", "message", "response"}
    assert data["hasError"] is True
    assert data["statusCode"] == status_code
    assert isinstance(data["message"]["general"], list)
    if general is not None:
        assert data["message"]["general"] == general
    return data


# ── Unexpected exceptions: generic 500 with an error_id ─────────────────────

@pytest.mark.parametrize("exc", [
    RuntimeError(SECRET_TEXT),
    KeyError(SECRET_TEXT),
    ValueError(SECRET_TEXT),
    requests.ConnectionError(SECRET_TEXT),
    ZeroDivisionError(SECRET_TEXT),
], ids=lambda e: type(e).__name__)
def test_unexpected_exception_is_a_generic_500(exc):
    response = run(raising(exc))
    data = assert_envelope(response, 500, [GENERIC_ERROR_MESSAGE])
    assert SECRET_TEXT not in str(response.data)
    assert "Traceback" not in str(response.data)
    assert len(data["response"]["error_id"]) == 64


def test_500_error_id_matches_the_error_log_entry():
    """The error-log viewer shows the entry under the same ID the client got,
    with the full details kept server-side."""
    class View(APIView):
        authentication_classes = []
        permission_classes = []

        def post(self, request):
            raise RuntimeError(SECRET_TEXT)

    request = factory.post("/x/", {"title": "x"}, format="json")
    _ = request.body  # what UniversalErrorHandlerMiddleware does for every request
    with mock.patch("mulearnbackend.middlewares.logger") as log:
        response = View.as_view()(request)
    logged = log.error.call_args.args[0]
    entries = list(logHandler("2026-12-15 10:00:00,000 ERROR " + logged + "\n").parse_logs())
    assert len(entries) == 1
    assert entries[0]["id"] == response.data["response"]["error_id"]
    assert SECRET_TEXT in logged  # the details are logged, not sent
    assert "RuntimeError" in logged


def test_same_error_on_same_route_gets_the_same_id():
    view = raising(RuntimeError("boom"))
    first = run(view).data["response"]["error_id"]
    second = run(view).data["response"]["error_id"]
    assert first == second


def test_500_rolls_back_the_transaction():
    with mock.patch("utils.exception.set_rollback") as rollback:
        run(raising(RuntimeError("boom")))
    rollback.assert_called()


def test_500_still_answers_when_the_error_log_cannot_be_written():
    with mock.patch("mulearnbackend.middlewares.logger") as log:
        log.error.side_effect = OSError("disk full")
        response = run(raising(RuntimeError(SECRET_TEXT)))
    data = assert_envelope(response, 500, [GENERIC_ERROR_MESSAGE])
    assert data["response"] == {}
    assert SECRET_TEXT not in str(response.data)


def test_500_for_an_exception_with_unprintable_text():
    class Weird(Exception):
        def __str__(self):
            raise RuntimeError("cannot print")

    with mock.patch("mulearnbackend.middlewares.logger"):
        response = run(raising(Weird()))
    assert_envelope(response, 500, [GENERIC_ERROR_MESSAGE])


# ── DRF and Django exceptions: envelope with the right status ───────────────

def test_validation_error_with_fields_keeps_them_in_message():
    exc = serializers.ValidationError({"email": ["Enter a valid email."],
                                       "non_field_errors": ["Passwords differ."]})
    data = assert_envelope(run(raising(exc)), 400, ["Passwords differ."])
    assert data["message"]["email"] == ["Enter a valid email."]


@pytest.mark.parametrize("detail,general", [
    ("Bad value.", ["Bad value."]),
    (["One.", "Two."], ["One.", "Two."]),
])
def test_validation_error_text_goes_to_general(detail, general):
    assert_envelope(run(raising(serializers.ValidationError(detail))), 400, general)


def test_serializer_raise_exception_is_an_envelope():
    class S(serializers.Serializer):
        name = serializers.CharField()

    class View(APIView):
        authentication_classes = []
        permission_classes = []

        def post(self, request):
            S(data=request.data).is_valid(raise_exception=True)

    data = assert_envelope(run(View, "post", data={}), 400, [])
    assert data["message"]["name"] == ["This field is required."]


@pytest.mark.parametrize("exc,status_code", [
    (Http404("db row u1 missing"), 404),
    (exceptions.NotFound(), 404),
    (exceptions.PermissionDenied(), 403),
    (DjangoPermissionDenied(), 403),
    (exceptions.NotAuthenticated(), 403),
    (exceptions.AuthenticationFailed(), 403),
    (exceptions.ParseError(), 400),
    (exceptions.UnsupportedMediaType("text/x"), 415),
], ids=lambda v: type(v).__name__ if not isinstance(v, int) else str(v))
def test_framework_errors_are_envelopes_with_their_status(exc, status_code):
    data = assert_envelope(run(raising(exc)), status_code)
    assert data["message"]["general"]
    assert "db row u1" not in str(data)


def test_not_authenticated_with_an_auth_header_is_401():
    class Auth:
        def authenticate(self, request):
            return None

        def authenticate_header(self, request):
            return 'Bearer realm="api"'

    view = raising(exceptions.NotAuthenticated(), authentication_classes=[Auth])
    response = run(view)
    assert_envelope(response, 401)
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'


def test_method_not_allowed_is_an_envelope():
    data = assert_envelope(run(raising(RuntimeError()), "delete"), 405)
    assert "DELETE" in data["message"]["general"][0]


def test_bad_json_is_an_envelope():
    class View(APIView):
        authentication_classes = []
        permission_classes = []

        def post(self, request):
            return CustomResponse(response=dict(request.data)).get_success_response()

    request = factory.post("/x/", "{not json", content_type="application/json")
    assert_envelope(View.as_view()(request), 400)


def test_throttled_is_429_and_keeps_retry_after():
    class Never(BaseThrottle):
        def allow_request(self, request, view):
            return False

        def wait(self):
            return 30

    class View(APIView):
        authentication_classes = []
        permission_classes = []
        throttle_classes = [Never]

        def get(self, request):
            return CustomResponse().get_success_response()

    response = run(View)
    assert_envelope(response, 429)
    assert response["Retry-After"] == "30"


def test_uncaught_custom_exception_is_a_400_with_its_message():
    response = run(raising(CustomException("This KKEM account is already connected")))
    assert_envelope(response, 400, ["This KKEM account is already connected"])


def test_token_envelope_with_status_code_1000_is_kept_as_is():
    """The dashboard refreshes the token on statusCode 1000."""
    body = {"hasError": True, "message": {"general": ["Token Expired or Invalid"]}, "statusCode": 1000}
    response = run(raising(UnauthorizedAccessException(body)))
    assert response.status_code == 403
    assert response.data == body


def test_unauthorized_access_text_becomes_an_envelope():
    response = run(raising(UnauthorizedAccessException("Token Expired or Invalid")))
    assert_envelope(response, 403, ["Token Expired or Invalid"])


def test_success_responses_are_untouched():
    class View(APIView):
        authentication_classes = []
        permission_classes = []

        def get(self, request):
            return CustomResponse(response={"a": 1}).get_success_response()

    response = run(View)
    assert response.status_code == 200
    assert response.data == {"hasError": False, "statusCode": 200,
                             "message": {"general": []}, "response": {"a": 1}}


def test_view_returned_failure_responses_are_untouched():
    class View(APIView):
        authentication_classes = []
        permission_classes = []

        def get(self, request):
            return CustomResponse(general_message="Invalid muid").get_failure_response()

    response = run(View)
    assert_envelope(response, 400, ["Invalid muid"])


# ── Token checks: our text or a generic one, never a library's ──────────────

class Protected(APIView):
    authentication_classes = [perm.CustomizePermission]

    def get(self, request):
        return CustomResponse().get_success_response()


@pytest.mark.parametrize("auth,leak", [
    ("not-a-jwt", "Not enough segments"),
    (jwt.encode({"id": USER_ID}, "wrong-key", algorithm="HS256"), "Signature verification failed"),
    (jwt.encode({"id": USER_ID, "tokenType": "access"}, SECRET_KEY, algorithm="HS256"), "strptime"),
    (jwt.encode({"id": USER_ID, "tokenType": "access", "expiry": "soon"}, SECRET_KEY, algorithm="HS256"), "does not match format"),
    (jwt.encode({"id": USER_ID, "exp": 1}, SECRET_KEY, algorithm="HS256"), "Signature has expired"),
], ids=["garbage", "bad-signature", "no-expiry", "bad-expiry", "jwt-exp-expired"])
def test_bad_tokens_get_a_generic_message_and_status_1000(auth, leak):
    response = run(Protected, auth=auth)
    assert response.status_code == 403
    assert response.data["statusCode"] == 1000
    assert response.data["message"]["general"] == ["Token Expired or Invalid"]
    assert leak not in str(response.data)


@pytest.mark.parametrize("auth,message", [
    (token(expires_in=timedelta(minutes=-1)), "Token Expired or Invalid"),
    (token(tokenType="refresh"), "Token Expired or Invalid"),
], ids=["expired", "refresh-token"])
def test_our_own_token_messages_are_kept(auth, message):
    response = run(Protected, auth=auth)
    assert response.status_code == 403
    assert response.data["statusCode"] == 1000
    assert response.data["message"]["general"] == [message]


@pytest.mark.parametrize("header,message", [
    ("Basic abc", "Invalid token header"),
    ("Bearer ", "Empty Token"),
])
def test_header_problems_keep_their_message(header, message):
    request = factory.get("/x/", HTTP_AUTHORIZATION=header)
    response = Protected.as_view()(request)
    assert response.data["message"]["general"] == [message]


def test_token_error_message_helper():
    assert perm.token_error_message(UnauthorizedAccessException("Empty Token")) == "Empty Token"
    assert perm.token_error_message(UnauthorizedAccessException({"a": 1})) == "Token Expired or Invalid"
    assert perm.token_error_message(ValueError(SECRET_TEXT)) == "Token Expired or Invalid"


def test_launchpad_bad_token_gets_a_generic_message():
    from utils.launchpad_permission import LaunchpadJWTPermission

    class LP(APIView):
        authentication_classes = [LaunchpadJWTPermission]

        def get(self, request):
            return CustomResponse().get_success_response()

    response = run(LP, auth="not-a-jwt")
    assert response.status_code == 403
    assert response.data["message"]["general"] == ["Token Expired or Invalid"]
    assert "segments" not in str(response.data)


# ── Permission refusals are 403 ─────────────────────────────────────────────

@pytest.fixture
def plain_user(monkeypatch):
    monkeypatch.setattr(perm, "verified_role_titles", lambda user_id: frozenset({"Student"}))
    monkeypatch.setattr(perm, "get_dynamic_access", lambda type: {"roles": [], "users": []})


@pytest.fixture
def admin_user(monkeypatch):
    monkeypatch.setattr(perm, "verified_role_titles",
                        lambda user_id: frozenset({RoleType.ADMIN.value}))
    monkeypatch.setattr(perm, "get_dynamic_access", lambda type: {"roles": [], "users": []})


def guarded(decorator):
    class View(APIView):
        authentication_classes = [perm.CustomizePermission]

        @decorator
        def get(self, request):
            return CustomResponse().get_success_response()

    return View


GUARDS = {
    "role_required": perm.role_required([RoleType.ADMIN.value]),
    "RoleRequired": perm.RoleRequired([RoleType.ADMIN.value]),
    "verified_role_required": perm.verified_role_required([RoleType.ADMIN.value]),
    "require_roles": perm.require_roles(RoleType.ADMIN),
    "capability_required": perm.capability_required("Manage Organization"),
    "dynamic_role_required": perm.dynamic_role_required("Manage Organization"),
}


@pytest.mark.parametrize("name", list(GUARDS))
def test_refusal_is_403(plain_user, name):
    response = run(guarded(GUARDS[name]), auth=token())
    data = assert_envelope(response, 403)
    assert data["message"]["general"][0] in (perm.ROLE_REQUIRED_MESSAGE, perm.PERMISSION_REQUIRED_MESSAGE)
    # The dashboard must not read a refusal as an expired token.
    assert "token" not in data["message"]["general"][0].lower()


@pytest.mark.parametrize("name", [n for n in GUARDS if n != "dynamic_role_required"])
def test_allowed_caller_still_passes(admin_user, name):
    # dynamic_role_required grants only dynamic access: covered just below.
    response = run(guarded(GUARDS[name]), auth=token(roles=(RoleType.ADMIN.value,)))
    assert response.status_code == 200


def test_dynamic_role_required_passes_a_granted_user(monkeypatch):
    monkeypatch.setattr(perm, "verified_role_titles", lambda user_id: frozenset())
    monkeypatch.setattr(perm, "get_dynamic_access", lambda type: {"roles": [], "users": [USER_ID]})
    response = run(guarded(GUARDS["dynamic_role_required"]), auth=token())
    assert response.status_code == 200


def test_has_role_class_refusal_is_403(plain_user):
    class View(APIView):
        authentication_classes = [perm.CustomizePermission]
        permission_classes = [perm.HasRole.of(RoleType.ADMIN)]

        def get(self, request):
            return CustomResponse().get_success_response()

    data = assert_envelope(run(View, auth=token()), 403, [perm.ROLE_REQUIRED_MESSAGE])
    assert data["statusCode"] == 403


def test_mentor_deactivated_is_403(monkeypatch):
    monkeypatch.setattr(perm.UserMentor.objects, "filter",
                        lambda **kw: mock.Mock(exists=lambda: False))
    response = run(guarded(perm.mentor_active_required), auth=token())
    assert_envelope(response, 403, ["Your mentor account is deactivated. Please contact an administrator."])


def test_forbidden_response_shape():
    response = CustomResponse(general_message="No.").get_forbidden_response()
    assert response.status_code == 403
    assert response.data == {"hasError": True, "statusCode": 403,
                             "message": {"general": ["No."]}, "response": {}}


# ── hidden_error ────────────────────────────────────────────────────────────

def test_hidden_error_logs_details_and_returns_the_public_text(caplog):
    with caplog.at_level(logging.ERROR, logger="utils.exception"):
        try:
            raise RuntimeError(SECRET_TEXT)
        except RuntimeError:
            text = exc_module.hidden_error("unit_test", "Nope.")
    assert text == "Nope."
    record = caplog.records[-1]
    assert "unit_test" in record.getMessage()
    assert SECRET_TEXT in str(record.exc_info[1])


def test_hidden_error_default_text():
    try:
        raise RuntimeError(SECRET_TEXT)
    except RuntimeError:
        assert exc_module.hidden_error("x") == GENERIC_ERROR_MESSAGE


# ── Former str(e) leaks ─────────────────────────────────────────────────────

def test_auth_proxy_hides_connection_details():
    from api.auth import auth_views

    with mock.patch.object(auth_views.requests, "post",
                           side_effect=requests.ConnectionError(SECRET_TEXT)):
        response = run(auth_views.UserAuthenticationProxyAPI, "post",
                       data={"emailOrMuid": "a@b.c", "password": "x"})
    assert response.data["hasError"] is True
    assert response.data["message"]["general"] == ["Authentication server error. Please try again."]
    assert SECRET_TEXT not in str(response.data)


def test_auth_proxy_timeout_message_unchanged():
    from api.auth import auth_views

    with mock.patch.object(auth_views.requests, "post", side_effect=requests.Timeout()):
        response = run(auth_views.UserAuthenticationProxyAPI, "post",
                       data={"emailOrMuid": "a@b.c", "password": "x"})
    assert response.data["message"]["general"] == ["Authentication server timeout"]


def _logged_hidden_errors(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("hidden_error")]


@pytest.mark.parametrize("exc", [
    requests.ConnectionError(SECRET_TEXT),
    requests.Timeout(SECRET_TEXT),
    requests.exceptions.SSLError(SECRET_TEXT),
], ids=lambda e: type(e).__name__)
def test_event_image_fetch_hides_but_logs_connection_details(caplog, exc):
    from api.dashboard.events import event_image_utils

    with caplog.at_level(logging.ERROR, logger="utils.exception"), \
            mock.patch.object(event_image_utils, "_url_is_safe_for_fetch", return_value=True), \
            mock.patch.object(event_image_utils.requests.Session, "get", side_effect=exc):
        path, error = event_image_utils.fetch_event_image_from_url("https://example.com/a.png", "cover")
    assert path is None
    assert error == "Failed to download image: connection error"
    logged = _logged_hidden_errors(caplog)
    assert len(logged) == 1
    assert "event_image_fetch" in logged[0].getMessage()
    assert logged[0].exc_info[1] is exc  # the details are kept server-side


@pytest.mark.parametrize("exc,message,where", [
    (requests.ConnectionError(SECRET_TEXT), "URL is not allowed",
     "media_image_fetch_blocked_or_unreachable"),
    (requests.Timeout(SECRET_TEXT), "Failed to download image: connection error",
     "media_image_fetch"),
], ids=["connection-or-blocked", "timeout"])
def test_media_image_fetch_keeps_messages_and_logs_details(caplog, exc, message, where):
    from api.dashboard.media_content import image_utils

    with caplog.at_level(logging.ERROR, logger="utils.exception"), \
            mock.patch.object(image_utils, "_url_is_safe_for_fetch", return_value=True), \
            mock.patch.object(image_utils.requests.Session, "get", side_effect=exc):
        path, error = image_utils.fetch_image_from_url("https://example.com/a.png", "posters")
    assert path is None
    assert error == message
    assert SECRET_TEXT not in error
    logged = _logged_hidden_errors(caplog)
    assert len(logged) == 1
    assert f"where={where}" in logged[0].getMessage()
    assert logged[0].exc_info[1] is exc


def test_user_delete_hides_unexpected_errors(admin_user):
    from api.dashboard.user import dash_user_views

    with mock.patch.object(dash_user_views.User.objects, "get",
                           side_effect=RuntimeError(SECRET_TEXT)):
        response = run(dash_user_views.UserGetPatchDeleteAPI, "delete",
                       auth=token(roles=(RoleType.ADMIN.value,)), user_id="u9")
    assert_envelope(response, 400, [GENERIC_ERROR_MESSAGE])
    assert SECRET_TEXT not in str(response.data)


def test_user_delete_missing_user_message(admin_user):
    from api.dashboard.user import dash_user_views

    with mock.patch.object(dash_user_views.User.objects, "get",
                           side_effect=dash_user_views.User.DoesNotExist("User matching query does not exist.")):
        response = run(dash_user_views.UserGetPatchDeleteAPI, "delete",
                       auth=token(roles=(RoleType.ADMIN.value,)), user_id="u9")
    assert_envelope(response, 400, ["User not found."])


def test_error_log_view_hides_file_errors(admin_user):
    from api.dashboard.error_log import error_view

    with mock.patch.object(error_view, "get_log_handler",
                           side_effect=IOError(f"[Errno 2] No such file: '/srv/app/{SECRET_TEXT}'")):
        response = run(error_view.LoggerAPI, auth=token(roles=(RoleType.ADMIN.value,)))
    assert_envelope(response, 400, ["Could not read the log file."])
    assert SECRET_TEXT not in str(response.data)


def test_kkem_integration_hides_decrypt_errors():
    from api.register import serializers as reg

    with mock.patch.object(reg, "decrypt_kkem_data", side_effect=ValueError(SECRET_TEXT)):
        with pytest.raises(serializers.ValidationError) as caught:
            reg.IntegrationSerializer().validate_param("x")
    assert str(caught.value.detail[0]) == "Invalid integration details."


def test_kkem_integration_keeps_its_own_message():
    from api.register import serializers as reg

    exists = mock.Mock(exists=lambda: True)
    with mock.patch.object(reg, "decrypt_kkem_data",
                           return_value={"jsid": ["j"], "dwms_id": ["d"]}), \
            mock.patch.object(reg.IntegrationAuthorization.objects, "filter", return_value=exists):
        with pytest.raises(serializers.ValidationError) as caught:
            reg.IntegrationSerializer().validate_param("x")
    assert str(caught.value.detail[0]) == "This KKEM account is already connected to another user"


def test_unknown_integration_title():
    from api.register import serializers as reg

    with mock.patch.object(reg.Integration.objects, "get",
                           side_effect=reg.Integration.DoesNotExist(SECRET_TEXT)):
        with pytest.raises(serializers.ValidationError) as caught:
            reg.IntegrationSerializer().validate_title("x")
    assert str(caught.value.detail[0]) == "Unknown integration."


# ── Intern leaderboard "me" for an Admin (dashboard shows rank 0 on 400) ────

def test_leaderboard_me_admin_not_ranked_is_400_not_403(admin_user):
    from api.dashboard.intern.leaderboard import leaderboard_views as lb

    with mock.patch.object(lb, "ranked_members", return_value=[]):
        response = run(lb.InternLeaderboardMeAPI, auth=token(roles=(RoleType.ADMIN.value,)))
    assert_envelope(response, 400, ["Not found in leaderboard."])


def test_leaderboard_me_other_roles_are_refused(plain_user):
    from api.dashboard.intern.leaderboard import leaderboard_views as lb

    response = run(lb.InternLeaderboardMeAPI, auth=token())
    assert_envelope(response, 403)
