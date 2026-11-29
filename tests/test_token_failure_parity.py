"""The base views' token failures match the legacy views' exactly (issue 0026).

Old app builds refresh their token on a 401 or 403 with statusCode 1000 (docs/architecture/07-api-standards.md),
so a new view must fail a bad token the way a legacy one does. Each case sends the same Authorization
header to a legacy view guarded by utils.permission and to a building_blocks base view, and compares
the HTTP status and the body.
"""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from django.conf import settings
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from building_blocks.api import MuLearnAPIView, PublicAPIView
from utils.permission import CustomizePermission, OptionalAuthentication

factory = APIRequestFactory()


def token(*, key=None, **claims):
    payload = {
        "id": "0b6e4c1e-2f0a-4c8e-9a51-0c2e1b7f4d10",
        "muid": "asha@mulearn",
        "roles": [],
        "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S%z"),
    }
    payload.update(claims)
    payload = {name: value for name, value in payload.items() if value is not None}
    return jwt.encode(payload, key or settings.SECRET_KEY, algorithm="HS256")


EXPIRED = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S%z")

# Basic headers are left out: legacy views keep DRF's default authenticators, whose BasicAuthentication
# answers a Basic header before the token check runs. The base views fail it as a token failure.
FAILING_HEADERS = {
    "no header": None,
    "another scheme": "Token abc",
    "prefix only": "Bearer",
    "prefix and a space": "Bearer ",
    "not a JWT": "Bearer not-a-token",
    "lowercase prefix": f"bearer {token()}",
    "another key": f"Bearer {token(key='another-key-entirely-another-key-entirely')}",
    "expired": f"Bearer {token(expiry=EXPIRED)}",
    "no expiry": f"Bearer {token(expiry=None)}",
    "unreadable expiry": f"Bearer {token(expiry='tomorrow')}",
    "no user id": f"Bearer {token(id=None)}",
    "empty user id": f"Bearer {token(id='')}",
    "alg none": "Bearer " + jwt.encode({"id": "x", "expiry": "2999-01-01 00:00:00+0000"}, None, algorithm="none"),
}


class LegacyGuarded(APIView):
    permission_classes = [CustomizePermission]

    def get(self, request):
        return None


class LegacyOptional(APIView):
    authentication_classes = [OptionalAuthentication]

    def get(self, request):
        return None


# Mark both as legacy views, as the exception handler tells them apart by their package.
LegacyGuarded.__module__ = LegacyOptional.__module__ = "api.testing"


class Guarded(MuLearnAPIView):
    def get(self, request):
        return self.ok()


class Public(PublicAPIView):
    public_reason = "Compared with a legacy view that reads a token when one is sent."

    def get(self, request):
        return self.ok()


def call(view_class, authorization):
    extra = {} if authorization is None else {"HTTP_AUTHORIZATION": authorization}
    return view_class.as_view()(factory.get("/test/", **extra))


@pytest.mark.parametrize("authorization", FAILING_HEADERS.values(), ids=FAILING_HEADERS.keys())
def test_a_base_view_fails_a_bad_token_exactly_as_a_legacy_view_does(authorization):
    legacy = call(LegacyGuarded, authorization)
    new = call(Guarded, authorization)

    assert legacy.data["statusCode"] == 1000
    assert (new.status_code, new.data) == (legacy.status_code, legacy.data)


@pytest.mark.parametrize(
    "authorization",
    [header for header in FAILING_HEADERS.values() if header is not None],
    ids=[name for name, header in FAILING_HEADERS.items() if header is not None],
)
def test_a_public_view_fails_a_bad_token_exactly_as_optional_authentication_does(authorization):
    legacy = call(LegacyOptional, authorization)
    new = call(Public, authorization)

    assert legacy.data["statusCode"] == 1000
    assert (new.status_code, new.data) == (legacy.status_code, legacy.data)
