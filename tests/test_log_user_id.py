"""Legacy token authentication puts the caller's id on the request's log lines (issue 0018, drift fix F6).

Legacy views authenticate with utils.permission (CustomizePermission, OptionalAuthentication), which
never called bind_user_id, so user_id was null on every legacy log line. Here, not in
building_blocks/tests, because building_blocks never imports legacy code.
"""

import io
import json
import logging
from types import SimpleNamespace

import pytest
from django.test import Client, RequestFactory, override_settings
from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

from building_blocks.observability import context
from building_blocks.observability.logging import JsonFormatter
from tests.characterization.harness import mint_token
from utils.permission import CustomizePermission, JWTUtils, OptionalAuthentication

USER = SimpleNamespace(id="0b5c3f5e-8a2d-4c41-9d0e-2f1a3b4c5d6e", muid="person@mulearn")
logger = logging.getLogger("tests.log_user_id")


class SignedInView(APIView):
    authentication_classes = [CustomizePermission]
    permission_classes = []

    def get(self, request):
        logger.warning("signed-in view")
        return Response({})


class GuardedView(APIView):
    """CustomizePermission as a permission class, as the rest of the legacy views use it."""

    authentication_classes = []
    permission_classes = [CustomizePermission]

    def get(self, request):
        logger.warning("guarded view")
        return Response({})


class OptionalView(APIView):
    authentication_classes = [OptionalAuthentication]
    permission_classes = []

    def get(self, request):
        logger.warning("optional view")
        return Response({})


class PublicView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        logger.warning("public view")
        return Response({})


urlpatterns = [
    path("signed-in/", SignedInView.as_view()),
    path("guarded/", GuardedView.as_view()),
    path("optional/", OptionalView.as_view()),
    path("public/", PublicView.as_view()),
]


@pytest.fixture
def lines():
    """The JSON lines the views log, formatted inside the request, before the middleware clears the context."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    finally:
        logger.removeHandler(handler)


def bearer():
    return f"Bearer {mint_token(USER, roles=['Student'])}"


@override_settings(ROOT_URLCONF=__name__)
@pytest.mark.parametrize("route", ["/signed-in/", "/guarded/", "/optional/"])
def test_a_token_callers_log_lines_carry_their_user_id(lines, route):
    response = Client().get(route, HTTP_AUTHORIZATION=bearer())

    assert response.status_code == 200
    assert [line["user_id"] for line in lines()] == [USER.id]
    assert lines()[0]["request_id"] == response["X-Request-Id"]


@override_settings(ROOT_URLCONF=__name__)
@pytest.mark.parametrize("route", ["/public/", "/optional/"])
def test_an_anonymous_callers_log_lines_carry_no_user_id(lines, route):
    response = Client().get(route)

    assert response.status_code == 200
    assert [line["user_id"] for line in lines()] == [None]


@override_settings(ROOT_URLCONF=__name__)
def test_the_user_id_doesnt_outlive_its_request(lines):
    Client().get("/signed-in/", HTTP_AUTHORIZATION=bearer())
    Client().get("/public/")

    assert [line["user_id"] for line in lines()] == [USER.id, None]
    assert context.current_user_id() is None


def test_a_token_check_outside_a_request_binds_nothing():
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=bearer())

    _, payload = JWTUtils.is_jwt_authenticated(request)

    assert payload["id"] == USER.id
    assert context.current_user_id() is None


def test_a_refused_token_binds_nothing():
    token = mint_token(USER, roles=[], expires_in_seconds=-60)
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
    request_token = context.request_id.set("req_0123456789abcdef0123456789abcdef")
    try:
        assert not JWTUtils.is_logged_in(request)
        assert context.current_user_id() is None
    finally:
        context.request_id.reset(request_token)
