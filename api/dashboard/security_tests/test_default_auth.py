"""Security audit P1.2 + P1.3 (R1): closed by default, public by label.

Every DRF view without its own classes now uses DefaultJWTAuthentication +
RequireLogin (utils/default_auth.py). A view is open to anonymous callers only
when its class carries @public_endpoint (utils/public_endpoint.py).
SECURITY_DEFAULT_AUTH_MODE "log" (the default) lets a refused request through
and logs auth_default_would_deny; "enforce" refuses it.

These tests use throwaway views; test_route_defaults.py checks every real URL.
No database: the account lookup is stubbed "active" by the root conftest.
"""
import base64
import logging
import os
import subprocess
import sys
from datetime import timedelta
from unittest import mock

import pytest
from django.conf import settings
from django.test import override_settings
from rest_framework.authentication import BasicAuthentication, SessionAuthentication
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from api.dashboard.security_tests.test_mu_jwt_auth import (
    BAD_TOKENS,
    INVALID_HEADER,
    TOKEN_INVALID,
    USER_ID,
    VALID,
    _expiry,
    main_payload,
    sign,
)
from utils import default_auth, permission
from utils.default_auth import DefaultJWTAuthentication, RequireLogin, default_auth_mode
from utils.launchpad_permission import LaunchpadJWTPermission, MainOrLaunchpadJWTAuthentication
from utils.permission import CustomizePermission, OptionalAuthentication, TokenPrincipal
from utils.public_endpoint import public_endpoint, public_label, public_methods

factory = APIRequestFactory()
LAUNCHPAD = sign(main_payload(user_type="company"))
EXPIRED = BAD_TOKENS["expired_1s"]
# A Basic header (a made-up user, built at run time: not a credential).
BASIC_HEADER = "Basic " + base64.b64encode(b"someone:" + b"x").decode()
REFRESH = BAD_TOKENS["refresh"]

# Tokens a private view must refuse at the door, and the message each gets.
REFUSED = {
    **{f"token:{k}": (f"Bearer {v}", TOKEN_INVALID) for k, v in BAD_TOKENS.items()},
    "basic_auth": (BASIC_HEADER, TOKEN_INVALID),
    "bearer_only": ("Bearer", TOKEN_INVALID),
    "bearer_extra_part": (f"Bearer {VALID} extra", TOKEN_INVALID),
    "lowercase_scheme": (f"bearer {VALID}", TOKEN_INVALID),
}


class Seen:
    """What the handler saw, when it ran at all."""
    calls = []

    @staticmethod
    def handler(view, request, *args, **kwargs):
        Seen.calls.append((request.method, request.user, request.auth))
        return Response({"ran": True})


def _handler(view, request, *args, **kwargs):
    return Seen.handler(view, request, *args, **kwargs)


@pytest.fixture(autouse=True)
def _reset_seen():
    Seen.calls = []
    default_auth._warned_bad_mode.clear()
    yield


def make_view(*, label=None, auth=None, perms=None, methods=("get", "post")):
    attrs = {m: _handler for m in methods}
    if auth is not None:
        attrs["authentication_classes"] = auth
    if perms is not None:
        attrs["permission_classes"] = perms
    cls = type("ThrowawayView", (APIView,), attrs)
    if label is not None:
        cls = label(cls)
    return cls.as_view()


def call(view, method="get", header=None, mode="enforce"):
    kwargs = {"HTTP_AUTHORIZATION": header} if header is not None else {}
    request = getattr(factory, method)("/throwaway/", **kwargs)
    with override_settings(SECURITY_DEFAULT_AUTH_MODE=mode):
        response = view(request)
    response.render()
    return response


def general(response):
    return response.data["message"]["general"][0]


def would_deny_lines(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("auth_default_would_deny")]


# ------------------------------------------------------------------ settings


def test_drf_defaults_are_the_closed_classes():
    rf = settings.REST_FRAMEWORK
    assert rf["DEFAULT_AUTHENTICATION_CLASSES"] == ["utils.default_auth.DefaultJWTAuthentication"]
    assert rf["DEFAULT_PERMISSION_CLASSES"] == ["utils.default_auth.RequireLogin"]
    assert APIView.authentication_classes == [DefaultJWTAuthentication]
    assert APIView.permission_classes == [RequireLogin]


def test_session_and_basic_auth_are_gone():
    # Nothing used them (JSON renderer only, request.user never read), and a
    # Basic header now gets the normal refusal, not DRF's 401 + Basic prompt.
    assert SessionAuthentication not in APIView.authentication_classes
    assert BasicAuthentication not in APIView.authentication_classes
    response = call(make_view(), header=BASIC_HEADER)
    assert response.status_code == 403
    assert "Basic" not in response.get("WWW-Authenticate", "")


def test_drf_loads_the_defaults_before_the_apps_are_ready():
    """DRF reads DEFAULT_AUTHENTICATION_CLASSES while rest_framework.views is
    still importing. utils.permission imports rest_framework.views (through
    utils.exception) and the models, so it must not be the module named there:
    a fresh interpreter that imports DRF first would fail with a circular
    import."""
    code = (
        "import django; django.setup();"
        "from rest_framework.test import APIClient;"
        "from rest_framework.views import APIView;"
        "print(APIView.permission_classes[0].__name__)"
    )
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "mulearnbackend.settings"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env,
        cwd=settings.BASE_DIR, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("RequireLogin")


# ---------------------------------------------------------------------- mode


@pytest.mark.parametrize("value, expected", [
    (None, "log"), ("", "log"), ("log", "log"), ("LOG", "log"), (" log ", "log"),
    ("enforce", "enforce"), ("Enforce", "enforce"),
    ("enforced", "enforce"), ("off", "enforce"), ("true", "enforce"), ("0", "enforce"),
])
def test_mode_values(value, expected):
    with override_settings(SECURITY_DEFAULT_AUTH_MODE=value):
        assert default_auth_mode() == expected


def test_mode_unset_means_log():
    with override_settings():
        del settings.SECURITY_DEFAULT_AUTH_MODE
        assert default_auth_mode() == "log"


def test_unknown_mode_fails_closed_and_warns_once(caplog):
    caplog.set_level(logging.WARNING, logger="security")
    with override_settings(SECURITY_DEFAULT_AUTH_MODE="enforced"):
        assert default_auth_mode() == "enforce"
        assert default_auth_mode() == "enforce"
        response = call(make_view(), mode="enforced")
    assert response.status_code == 403
    warnings = [r for r in caplog.records if "is unknown" in r.getMessage()]
    assert len(warnings) == 1


def test_mode_is_read_per_request():
    view = make_view()
    assert call(view, mode="log").status_code == 200
    assert call(view, mode="enforce").status_code == 403
    assert call(view, mode="log").status_code == 200


# ----------------------------------------------------- private (unlabelled)


def test_anonymous_on_private_view_enforce():
    response = call(make_view())
    assert response.status_code == 403
    assert response.data["statusCode"] == 1000  # the dashboard sends the user to log in
    assert general(response) == INVALID_HEADER
    assert Seen.calls == []


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_bad_token_on_private_view_enforce(name):
    header, message = REFUSED[name]
    response = call(make_view(), header=header)
    assert response.status_code == 403, name
    assert response.data["statusCode"] == 1000
    assert general(response) == message
    assert Seen.calls == []


@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete"])
def test_every_method_is_closed(method):
    view = make_view(methods=(method,))
    assert call(view, method).status_code == 403
    assert call(view, method, header=f"Bearer {EXPIRED}").status_code == 403
    assert Seen.calls == []


def test_anonymous_on_private_view_log_mode_passes_and_logs_once(caplog):
    caplog.set_level(logging.WARNING, logger="security")
    response = call(make_view(), mode="log")
    assert response.status_code == 200
    assert len(Seen.calls) == 1
    lines = would_deny_lines(caplog)
    assert len(lines) == 1
    text = lines[0].getMessage()
    assert "method=GET" in text and "path=/throwaway/" in text and "token=none" in text
    assert "ThrowawayView" in text


@pytest.mark.parametrize("name", ["expired_1s", "refresh", "forged_key", "launchpad_company", "garbage"])
def test_bad_token_log_mode_passes_and_logs(name, caplog):
    caplog.set_level(logging.INFO, logger="security")
    token = BAD_TOKENS[name]
    response = call(make_view(), header=f"Bearer {token}", mode="log")
    assert response.status_code == 200
    lines = would_deny_lines(caplog)
    assert len(lines) == 1 and "token=invalid" in lines[0].getMessage()
    assert token not in caplog.text  # never log the token


def test_valid_token_on_private_view():
    for mode in ("log", "enforce"):
        Seen.calls = []
        response = call(make_view(), header=f"Bearer {VALID}", mode=mode)
        assert response.status_code == 200
        (method, user, auth), = Seen.calls
        assert isinstance(user, TokenPrincipal) and user.id == USER_ID
        assert auth["id"] == USER_ID


def test_valid_token_writes_no_would_deny(caplog):
    caplog.set_level(logging.INFO, logger="security")
    call(make_view(), header=f"Bearer {VALID}", mode="log")
    assert would_deny_lines(caplog) == []


@pytest.mark.parametrize("state", ["suspended", "missing"])
def test_suspended_or_deleted_user_is_refused_on_private_view(state, monkeypatch):
    monkeypatch.setattr(permission, "user_account_state", lambda user_id: state)
    response = call(make_view(), header=f"Bearer {VALID}")
    assert response.status_code == 403
    assert general(response) == TOKEN_INVALID
    assert Seen.calls == []


def test_launchpad_token_is_not_a_main_login():
    # The default authenticator never accepts a Launchpad token; views that
    # serve Launchpad users declare LaunchpadJWTPermission themselves.
    assert call(make_view(), header=f"Bearer {LAUNCHPAD}").status_code == 403


def test_options_is_open_on_private_view():
    response = call(make_view(), "options")
    assert response.status_code == 200
    assert Seen.calls == []


def test_head_is_closed_on_private_view():
    assert call(make_view(), "head").status_code == 403


def test_a_database_outage_is_an_error_not_a_refusal(monkeypatch):
    from django.db import OperationalError

    def down(user_id):
        raise OperationalError("db down")

    monkeypatch.setattr(permission, "user_account_state", down)
    response = call(make_view(), header=f"Bearer {VALID}")
    assert response.status_code == 500  # not a 403 that would log the user out
    assert Seen.calls == []


# ------------------------------------------------------------- public label


def test_public_view_anonymous():
    view = make_view(label=public_endpoint(reason="test"))
    for mode in ("log", "enforce"):
        assert call(view, "get", mode=mode).status_code == 200
        assert call(view, "post", mode=mode).status_code == 200


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_public_view_with_any_bad_header_still_works(name):
    # A visitor whose stored token expired still gets the public page.
    header, _ = REFUSED[name]
    response = call(make_view(label=public_endpoint(reason="test")), header=header)
    assert response.status_code == 200
    (method, user, auth), = Seen.calls
    assert auth is None


def test_public_view_does_not_check_or_log_tokens(caplog, monkeypatch):
    """Public methods skip the default authenticator entirely, as before: no
    account lookup, no token_rejected line (partner keys such as KKEM's are
    sent as Bearer <key> to public, @token_required views)."""
    lookups = []
    monkeypatch.setattr(permission, "user_account_state", lambda uid: lookups.append(uid) or "active")
    caplog.set_level(logging.DEBUG, logger="security")
    view = make_view(label=public_endpoint(reason="test"))
    for header in (f"Bearer {VALID}", f"Bearer {EXPIRED}", "Bearer partner-key-123", BASIC_HEADER):
        assert call(view, header=header, mode="log").status_code == 200
    assert lookups == []
    assert [r.getMessage() for r in caplog.records if r.name == "security"] == []


def test_suspended_user_on_public_view_is_served_as_anonymous(monkeypatch):
    monkeypatch.setattr(permission, "user_account_state", lambda user_id: "suspended")
    response = call(make_view(label=public_endpoint(reason="test")), header=f"Bearer {VALID}")
    assert response.status_code == 200


def test_method_level_label():
    view = make_view(label=public_endpoint("GET", reason="read is public"))
    assert call(view, "get").status_code == 200
    assert call(view, "head").status_code == 200
    assert call(view, "options").status_code == 200
    assert call(view, "post").status_code == 403
    assert call(view, "post", header=f"Bearer {EXPIRED}").status_code == 403
    assert call(view, "post", header=f"Bearer {VALID}").status_code == 200


def test_label_on_post_only_keeps_get_closed():
    view = make_view(label=public_endpoint("post", reason="form"))
    assert call(view, "post").status_code == 200
    assert call(view, "get").status_code == 403
    assert call(view, "head").status_code == 403


def test_label_is_not_inherited():
    @public_endpoint(reason="parent")
    class Parent(APIView):
        def get(self, request):
            return Seen.handler(self, request)

    class Child(Parent):
        pass

    assert public_methods(Parent) == frozenset({"GET", "HEAD"})
    assert public_label(Child) is None and public_methods(Child) == frozenset()
    assert call(Parent.as_view()).status_code == 200
    assert call(Child.as_view()).status_code == 403


def test_label_contents():
    @public_endpoint("get", reason="  Public list  ", review=" M4: heavy ")
    class V(APIView):
        def get(self, request):
            pass

        def post(self, request):
            pass

    assert public_label(V) == {
        "methods": frozenset({"GET", "HEAD"}), "reason": "Public list", "review": "M4: heavy",
    }
    assert public_label(V()) == public_label(V)


@pytest.mark.parametrize("kwargs, methods, error", [
    ({}, (), TypeError),                          # reason is required
    ({"reason": ""}, (), ValueError),
    ({"reason": "   "}, (), ValueError),
    ({"reason": None}, (), ValueError),
    ({"reason": "x", "review": ""}, (), ValueError),
    ({"reason": "x", "review": 5}, (), ValueError),
])
def test_label_needs_a_reason(kwargs, methods, error):
    with pytest.raises(error):
        public_endpoint(*methods, **kwargs)


def test_label_rejects_unknown_or_missing_methods():
    class V(APIView):
        def get(self, request):
            pass

    with pytest.raises(ValueError, match="unknown"):
        public_endpoint("FETCH", reason="x")(V)
    with pytest.raises(ValueError, match="unknown"):
        public_endpoint("OPTIONS", reason="x")(V)
    with pytest.raises(ValueError, match="no handler"):
        public_endpoint("POST", reason="x")(V)
    with pytest.raises(TypeError):
        public_endpoint(reason="x")(lambda request: None)


def test_unlabelled_views_have_no_public_methods():
    class V(APIView):
        def get(self, request):
            pass

    assert public_methods(V) == frozenset()
    assert public_methods(V()) == frozenset()


# ------------------------------------------- views with their own classes


def test_customize_permission_auth_view_is_unchanged():
    # 750 views: authentication_classes = [CustomizePermission]. request.user
    # is None there, which is why the default permission is not IsAuthenticated.
    view = make_view(auth=[CustomizePermission])
    response = call(view, header=f"Bearer {VALID}")
    assert response.status_code == 200
    (method, user, auth), = Seen.calls
    assert user is None and auth["id"] == USER_ID
    assert call(view).status_code == 403
    assert call(view, header=f"Bearer {EXPIRED}").status_code == 403


def test_explicit_customize_permission_permission_is_unchanged():
    view = make_view(perms=[CustomizePermission])
    assert call(view, header=f"Bearer {VALID}").status_code == 200
    assert call(view, mode="log").status_code == 403  # explicit permission refuses even in log mode
    assert call(view, header=f"Bearer {REFRESH}", mode="log").status_code == 403


def test_optional_authentication_get_public_post_needs_login():
    view = make_view(auth=[OptionalAuthentication], label=public_endpoint("GET", reason="read"))
    assert call(view, "get").status_code == 200
    assert call(view, "post").status_code == 403
    assert call(view, "post", header=f"Bearer {VALID}").status_code == 200
    # OptionalAuthentication still refuses a bad token, as before.
    assert call(view, "get", header=f"Bearer {EXPIRED}").status_code == 403


def test_launchpad_view_accepts_launchpad_tokens():
    view = make_view(auth=[LaunchpadJWTPermission])
    response = call(view, header=f"Bearer {LAUNCHPAD}")
    assert response.status_code == 200
    assert Seen.calls[0][2]["user_type"] == "company"
    assert call(view, header=f"Bearer {VALID}").status_code == 403


def test_main_or_launchpad_view_accepts_both():
    view = make_view(auth=[MainOrLaunchpadJWTAuthentication])
    assert call(view, header=f"Bearer {LAUNCHPAD}").status_code == 200
    assert call(view, header=f"Bearer {VALID}").status_code == 200
    assert call(view).status_code == 403


def test_explicit_empty_permissions_stay_open_and_need_a_label():
    # permission_classes = [] wins over the default; test_route_defaults
    # requires such views to carry the label so the openness is reviewed.
    view = make_view(perms=[])
    assert call(view).status_code == 200


def test_explicit_empty_authentication_with_default_permission_is_closed():
    view = make_view(auth=[])
    assert call(view).status_code == 403
    assert call(view, header=f"Bearer {VALID}").status_code == 403  # nothing can accept a token
    view = make_view(auth=[], label=public_endpoint(reason="test"))
    assert call(view).status_code == 200


def test_mixin_that_drops_authenticators_for_get():
    class PublicGetMixin:
        def get_authenticators(self):
            if getattr(self, "request", None) and self.request.method == "GET":
                return []
            return super().get_authenticators()

    attrs = {"get": _handler, "post": _handler, "authentication_classes": [CustomizePermission]}
    cls = public_endpoint("GET", reason="read")(type("V", (PublicGetMixin, APIView), attrs))
    view = cls.as_view()
    assert call(view, "get").status_code == 200
    assert call(view, "post").status_code == 403
    assert call(view, "post", header=f"Bearer {VALID}").status_code == 200


# ------------------------------------------------- body checks still apply


def test_role_checks_in_the_body_still_run_for_logged_in_users():
    from utils.permission import JWTUtils

    def handler(view, request):
        if "Admins" not in JWTUtils.fetch_role(request):
            return Response({"refused": True}, status=403)
        return Response({"ran": True})

    cls = type("V", (APIView,), {"get": handler})
    view = cls.as_view()
    assert call(view).status_code == 403  # door
    with mock.patch.object(permission, "verified_role_titles", lambda uid: frozenset({"Student"})):
        assert call(view, header=f"Bearer {VALID}").status_code == 403  # body
    with mock.patch.object(permission, "verified_role_titles", lambda uid: frozenset({"Admins"})):
        assert call(view, header=f"Bearer {VALID}").status_code == 200


def test_token_expiring_now_is_refused():
    token = sign(main_payload(expiry=_expiry(timedelta(seconds=-1))))
    assert call(make_view(), header=f"Bearer {token}").status_code == 403
