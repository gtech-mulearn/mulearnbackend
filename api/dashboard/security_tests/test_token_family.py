"""Security audit C2/H13: each route accepts only its own token family.

- Main routes: main-app ACCESS tokens only (no refresh, no Launchpad token).
- Launchpad routes: Launchpad ACCESS tokens only (no refresh, no main token).
- Views serving both (MainOrLaunchpadJWTAuthentication): each token is checked
  against its own family.

Throwaway views are used so only the auth classes run. No database.
"""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from mulearnbackend.settings import SECRET_KEY
from utils.launchpad_permission import LaunchpadJWTPermission, MainOrLaunchpadJWTAuthentication
from utils.permission import CustomizePermission, OptionalAuthentication

factory = APIRequestFactory()


def make_token(token_type="access", user_type=None, expires_in=timedelta(minutes=15), **extra):
    payload = {
        "id": "u1",
        "expiry": (datetime.now(timezone.utc) + expires_in).strftime("%Y-%m-%d %H:%M:%S%z"),
        **extra,
    }
    if token_type is not None:
        payload["tokenType"] = token_type
    if user_type is not None:
        payload["user_type"] = user_type
    else:
        payload.update({"muid": "u1@mulearn", "roles": ["Student"]})
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


MAIN_ACCESS = make_token()
MAIN_REFRESH = make_token("refresh", expires_in=timedelta(days=7))
MAIN_NO_TYPE = make_token(None)
LP_COMPANY = make_token(user_type="company")
LP_RECRUITER = make_token(user_type="recruiter")
LP_REFRESH = make_token("refresh", user_type="company", expires_in=timedelta(days=7))
LP_BAD_USER_TYPE = make_token(user_type="admin")
GOOGLE_SIGNUP = jwt.encode(
    {"email": "a@b.c", "tokenType": "google_signup",
     "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())},
    SECRET_KEY, algorithm="HS256",
)


class MainPermView(APIView):
    permission_classes = [CustomizePermission]

    def get(self, request):
        return Response({"ok": True})


class MainAuthView(APIView):
    authentication_classes = [CustomizePermission]

    def get(self, request):
        return Response({"ok": True})


class OptionalView(APIView):
    authentication_classes = [OptionalAuthentication]

    def get(self, request):
        return Response({"ok": True})


class LaunchpadView(APIView):
    authentication_classes = [LaunchpadJWTPermission]

    def get(self, request):
        return Response({"ok": True})


class EitherView(APIView):
    authentication_classes = [MainOrLaunchpadJWTAuthentication]

    def get(self, request):
        return Response({"user_type": request.auth.get("user_type")})


def get(view, token=None):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
    return view.as_view()(factory.get("/x/", **headers))


MAIN_VIEWS = [MainPermView, MainAuthView, OptionalView]


@pytest.mark.parametrize("view", MAIN_VIEWS, ids=lambda v: v.__name__)
def test_main_route_accepts_main_access_token(view):
    assert get(view, MAIN_ACCESS).status_code == 200


@pytest.mark.parametrize("view", MAIN_VIEWS, ids=lambda v: v.__name__)
@pytest.mark.parametrize(
    "token",
    [MAIN_REFRESH, MAIN_NO_TYPE, LP_COMPANY, LP_RECRUITER, LP_REFRESH, GOOGLE_SIGNUP],
    ids=["main_refresh", "main_no_type", "lp_company", "lp_recruiter", "lp_refresh", "google_signup"],
)
def test_C2_main_route_rejects_other_token_families(view, token):
    assert get(view, token).status_code in (401, 403)


def test_optional_auth_still_allows_anonymous():
    assert get(OptionalView).status_code == 200


@pytest.mark.parametrize("token", [LP_COMPANY, LP_RECRUITER], ids=["company", "recruiter"])
def test_launchpad_route_accepts_launchpad_access_token(token):
    assert get(LaunchpadView, token).status_code == 200


@pytest.mark.parametrize(
    "token",
    [LP_REFRESH, LP_BAD_USER_TYPE, MAIN_ACCESS, MAIN_REFRESH, GOOGLE_SIGNUP],
    ids=["lp_refresh", "lp_bad_user_type", "main_access", "main_refresh", "google_signup"],
)
def test_H13_launchpad_route_rejects_other_token_families(token):
    assert get(LaunchpadView, token).status_code in (401, 403)


@pytest.mark.parametrize(
    "token,user_type",
    [(MAIN_ACCESS, None), (LP_COMPANY, "company"), (LP_RECRUITER, "recruiter")],
    ids=["main", "company", "recruiter"],
)
def test_either_route_accepts_each_family_access_token(token, user_type):
    response = get(EitherView, token)
    assert response.status_code == 200
    assert response.data["user_type"] == user_type


@pytest.mark.parametrize(
    "token",
    [MAIN_REFRESH, LP_REFRESH, LP_BAD_USER_TYPE, GOOGLE_SIGNUP, "not-a-jwt"],
    ids=["main_refresh", "lp_refresh", "lp_bad_user_type", "google_signup", "garbage"],
)
def test_either_route_rejects_refresh_and_bad_tokens(token):
    assert get(EitherView, token).status_code in (401, 403)


def test_forged_token_is_rejected_even_when_routed_by_claim():
    """The routing peek does not verify the signature; the chosen check must."""
    forged = jwt.encode(
        {"id": "u1", "user_type": "company", "tokenType": "access",
         "expiry": (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S%z")},
        "wrong-key", algorithm="HS256",
    )
    assert get(EitherView, forged).status_code in (401, 403)


@pytest.mark.parametrize(
    "view", [EitherView, OptionalView, MainAuthView, MainPermView, LaunchpadView],
    ids=lambda v: v.__name__,
)
@pytest.mark.parametrize(
    "header", ["Bearer \xff\xfe", "\xff\xfe", "Bearer", "Basic abc"],
    ids=["non_utf8_token", "non_utf8_header", "empty_bearer", "wrong_scheme"],
)
def test_unreadable_auth_header_is_refused_not_500(view, header):
    """A header we can't read is a normal auth refusal, never a server error."""
    response = view.as_view()(factory.get("/x/", HTTP_AUTHORIZATION=header))
    assert response.status_code in (401, 403)
