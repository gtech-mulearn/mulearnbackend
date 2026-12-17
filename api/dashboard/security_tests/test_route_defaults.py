"""Security audit P1.2 + P1.3 (R1): every URL is closed unless labelled public.

Walks every route in the URL resolver and calls each HTTP method a view
defines, with the view's handlers replaced by a recorder, so no view body and
no database query runs. In "enforce" mode:

- a method WITHOUT @public_endpoint must be refused at the door (401/403) for
  every kind of missing or bad token, and its handler must not run;
- a method WITH the label must reach its handler for an anonymous caller.

So a new view nobody protected fails here, and so does a view opened with
permission_classes = [] / AllowAny without the label. Making a page public is
a reviewed change: the label says why (reason) and any doubt left (review).

The imports of the new modules are guarded so the same file runs on the code
before this change, where it fails: about 190 methods were open there.
"""
import base64
import re
from collections import defaultdict
from datetime import timedelta

import pytest
from django.conf import settings
from django.test import override_settings
from django.urls import get_resolver
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.views import APIView

from api.dashboard.security_tests.test_mu_jwt_auth import BAD_TOKENS, _expiry, main_payload, sign
from utils.launchpad_permission import LaunchpadJWTPermission, MainOrLaunchpadJWTAuthentication

try:
    from utils.default_auth import DefaultJWTAuthentication, RequireLogin
    from utils.public_endpoint import public_label, public_methods
except ImportError:  # the code before P1.2: nothing is labelled, no default
    DefaultJWTAuthentication = RequireLogin = None

    def public_label(view):
        return None

    def public_methods(view):
        return frozenset()

HANDLERS = ("get", "post", "put", "patch", "delete")
LAUNCHPAD_AUTH = (LaunchpadJWTPermission, MainOrLaunchpadJWTAuthentication)

# Routes that are not DRF views, so they can't carry the label. Each is
# checked on its own: the media files (public by design, P0.10 headers) and
# the debug toolbar (DEBUG only, never deployed).
NON_DRF_ROUTES = (
    re.compile(r"^\^?muback-media/"),
    re.compile(r"^api/v1/__debug__/"),
)

# Throttles (CollegeDetailsAPI...) count in the cache; no Redis in tests.
_LOCMEM = {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
NO_REDIS = {"default": _LOCMEM, "redis": _LOCMEM}

# Every kind of caller a closed method must refuse.
CALLERS = {
    "anonymous": None,
    "expired": BAD_TOKENS["expired_1s"],
    "refresh": BAD_TOKENS["refresh"],
    "forged": BAD_TOKENS["forged_key"],
    "garbage": BAD_TOKENS["garbage"],
    "launchpad": sign(main_payload(user_type="company")),
    "not_bearer": "Basic " + base64.b64encode(b"someone:" + b"x").decode(),  # made up
}


def _walk(patterns, prefix=""):
    for p in patterns:
        if hasattr(p, "url_patterns"):
            yield from _walk(p.url_patterns, prefix + str(p.pattern))
        else:
            yield prefix + str(p.pattern), p.callback


def _view_class(callback):
    cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
    return cls if isinstance(cls, type) and issubclass(cls, APIView) else None


def _concrete(path):
    path = path.lstrip("^").rstrip("$")
    path = re.sub(r"<uuid:\w+>", "00000000-0000-0000-0000-000000000001", path)
    path = re.sub(r"<int:\w+>", "1", path)
    path = re.sub(r"<(?:\w+:)?\w+>", "x0", path)
    path = re.sub(r"\(\?P<\w+>[^)]*\)", "x0", path)
    return "/" + path.replace("\\", "")


def _routes():
    drf, other = [], []
    for path, callback in _walk(get_resolver().url_patterns):
        cls = _view_class(callback)
        if cls is None:
            other.append(path)
            continue
        for method in HANDLERS:
            if callable(getattr(cls, method, None)):
                drf.append((path, _concrete(path), cls, method.upper()))
    return drf, other


DRF_ROUTES, OTHER_ROUTES = _routes()


def _spectacular_is_public_by_config(cls):
    # /api/schema/ (and docs when ENABLE_SWAGGER) take their permission from
    # SPECTACULAR_SETTINGS: IsAdminUser, or AllowAny when ENABLE_SWAGGER is set.
    return cls.__module__.startswith("drf_spectacular") and AllowAny in cls.permission_classes


def _is_public(cls, method):
    return method in public_methods(cls) or _spectacular_is_public_by_config(cls)


CLOSED = [r for r in DRF_ROUTES if not _is_public(r[2], r[3])]
PUBLIC = [r for r in DRF_ROUTES if _is_public(r[2], r[3])]


def _accepts_launchpad_tokens(cls):
    return any(issubclass(a, LAUNCHPAD_AUTH) for a in cls.authentication_classes)


@pytest.fixture
def recorded():
    """Replace every handler of every routed view with a recorder."""
    ran = []
    patched = []
    for cls in {r[2] for r in DRF_ROUTES}:
        for method in HANDLERS:
            if not callable(getattr(cls, method, None)):
                continue

            def recorder(self, request, *args, _cls=cls, _m=method, **kwargs):
                ran.append((_cls, _m.upper()))
                return Response({"recorded": True})

            patched.append((cls, method, cls.__dict__.get(method)))
            setattr(cls, method, recorder)
    try:
        yield ran
    finally:
        for cls, method, own in patched:
            if own is None:
                delattr(cls, method)
            else:
                setattr(cls, method, own)


def _send(client, method, url, token):
    kwargs = {}
    if token is not None:
        kwargs["HTTP_AUTHORIZATION"] = token if token.startswith("Basic") else f"Bearer {token}"
    return getattr(client, method.lower())(url, {} if method != "GET" else None, format="json", **kwargs)


def _name(route):
    path, _, cls, method = route
    return f"{method} {path} ({cls.__module__}.{cls.__name__})"


def test_the_sweep_sees_the_whole_api():
    assert len(DRF_ROUTES) > 1000
    assert {m for *_, m in DRF_ROUTES} == {"GET", "POST", "PUT", "PATCH", "DELETE"}


@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_closed_methods_refuse_every_bad_caller(caller, recorded):
    token = CALLERS[caller]
    client = APIClient(raise_request_exception=False)
    open_routes = []
    with override_settings(SECURITY_DEFAULT_AUTH_MODE="enforce"):
        for route in CLOSED:
            path, url, cls, method = route
            if caller == "launchpad" and _accepts_launchpad_tokens(cls):
                continue  # a Launchpad token is a valid login there
            recorded.clear()
            response = _send(client, method, url, token)
            if recorded or response.status_code not in (401, 403):
                open_routes.append(f"{_name(route)} -> {response.status_code}")
    assert open_routes == [], (
        f"{len(open_routes)} methods are open to a '{caller}' caller without "
        "@public_endpoint (utils/public_endpoint.py). Protect them, or label them "
        "public with a reason:\n" + "\n".join(open_routes)
    )


@pytest.mark.parametrize("caller", ["anonymous", "expired", "garbage", "not_bearer"])
def test_public_methods_reach_their_handler(caller, recorded):
    token = CALLERS[caller]
    client = APIClient(raise_request_exception=False)
    blocked = []
    with override_settings(SECURITY_DEFAULT_AUTH_MODE="enforce", CACHES=NO_REDIS):
        for route in PUBLIC:
            path, url, cls, method = route
            # Views with their own authenticator (OptionalAuthentication...)
            # still refuse a bad token, as before; only the default one is lenient.
            if token is not None and cls.authentication_classes not in ([DefaultJWTAuthentication], []):
                continue
            recorded.clear()
            response = _send(client, method, url, token)
            if (cls, method) not in recorded:
                blocked.append(f"{_name(route)} -> {response.status_code}")
    assert blocked == []


def test_labels_are_complete():
    problems = []
    for cls in {r[2] for r in PUBLIC} - {r[2] for r in PUBLIC if _spectacular_is_public_by_config(r[2])}:
        label = public_label(cls)
        if not label["reason"].strip():
            problems.append(f"{cls.__name__}: empty reason")
        own = {m.upper() for m in HANDLERS if callable(getattr(cls, m, None))}
        extra = label["methods"] - own - {"HEAD"}
        if extra:
            problems.append(f"{cls.__name__}: labels {sorted(extra)} it does not handle")
    assert problems == []


def test_labels_sit_only_on_routed_views():
    """A label on a class no URL serves is dead weight that hides nothing, but
    a label left on a base class would not open its subclasses either (labels
    are not inherited); this keeps the label list equal to the open list."""
    routed = {r[2] for r in DRF_ROUTES}
    seen = set()

    def subclasses(c):
        for s in c.__subclasses__():
            if s not in seen:
                seen.add(s)
                yield s
                yield from subclasses(s)

    stray = [
        f"{c.__module__}.{c.__name__}"
        for c in subclasses(APIView)
        if public_label(c) and c not in routed and not c.__module__.startswith("api.dashboard.security_tests")
    ]
    assert stray == []


def test_review_notes_are_listed(capsys):
    """Pages kept public with a doubt (a parked finding or something that
    looks wrong). Printed with -s so they stay visible."""
    notes = defaultdict(set)
    for path, _, cls, method in PUBLIC:
        label = public_label(cls)
        if label and label["review"]:
            notes[(label["review"], f"{cls.__module__}.{cls.__name__}")].add(f"{method} {path}")
    with capsys.disabled():
        print(f"\n{len(PUBLIC)} public methods; {len(notes)} views carry a review note:")
        for (review, view), routes in sorted(notes.items()):
            print(f"  [{review}] {view}: {', '.join(sorted(routes))}")
    assert notes  # the parked findings (C6, H8, H12...) are still open


def test_non_drf_routes_are_the_known_set():
    unknown = [p for p in OTHER_ROUTES if not any(r.match(p) for r in NON_DRF_ROUTES)]
    assert unknown == []
    # The toolbar's routes exist only where its app is installed (DEBUG at start-up).
    if "debug_toolbar" not in settings.INSTALLED_APPS:
        assert not any(p.startswith("api/v1/__debug__/") for p in OTHER_ROUTES)


def test_log_mode_lets_closed_methods_through_and_logs_each_once(recorded, caplog):
    """Watch first: in log mode the methods that rely on the door alone (no
    explicit classes) still reach their handler, and each request writes one
    auth_default_would_deny line to read before switching to enforce."""
    door_only = [
        r for r in CLOSED
        if r[2].authentication_classes == [DefaultJWTAuthentication]
        and r[2].permission_classes == [RequireLogin]
    ]
    assert door_only, "every closed view has its own classes: nothing relies on the default?"
    caplog.set_level("WARNING", logger="security")
    client = APIClient(raise_request_exception=False)
    problems = []
    with override_settings(SECURITY_DEFAULT_AUTH_MODE="log", CACHES=NO_REDIS):
        for route in door_only:
            path, url, cls, method = route
            recorded.clear()
            caplog.clear()
            _send(client, method, url, None)
            lines = [r for r in caplog.records if r.getMessage().startswith("auth_default_would_deny")]
            if (cls, method) not in recorded or len(lines) != 1:
                problems.append(f"{_name(route)}: ran={bool(recorded)} lines={len(lines)}")
    assert problems == []


def test_a_new_unprotected_view_is_closed():
    """The point of R1: a view added without any auth is refused, not open."""
    from django.urls import path as url_path

    class ForgotToProtect(APIView):
        def get(self, request):
            return Response({"secret": True})

    urlconf = type("urls", (), {"urlpatterns": [url_path("new/", ForgotToProtect.as_view())]})
    client = APIClient(raise_request_exception=False)
    with override_settings(ROOT_URLCONF=urlconf, SECURITY_DEFAULT_AUTH_MODE="enforce"):
        response = client.get("/new/")
        assert response.status_code == 403
        expired = sign(main_payload(expiry=_expiry(timedelta(seconds=-1))))
        assert client.get("/new/", HTTP_AUTHORIZATION=f"Bearer {expired}").status_code == 403
        valid = sign(main_payload())
        assert client.get("/new/", HTTP_AUTHORIZATION=f"Bearer {valid}").status_code == 200
