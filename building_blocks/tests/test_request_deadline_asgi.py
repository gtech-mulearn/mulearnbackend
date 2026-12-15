"""The request deadline under Django's ASGI handler, as daphne serves production until issue 0047.

Django runs the synchronous middleware and the view through asgiref's thread-sensitive executor;
the budget, a ContextVar, must reach the view's queries there, and the stop must still become the
503 every other middleware handles.
"""

import json

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.http import HttpResponse
from django.test import AsyncClient, override_settings
from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

from building_blocks import request_deadline

pytestmark = pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.wall = 1_765_800_000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.wall


@pytest.fixture
def clock(monkeypatch):
    clock = FakeTime()
    monkeypatch.setattr(request_deadline, "time", clock)
    return clock


def slow_select():
    request_deadline.time.now += 10
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")


def plain_view(request):
    slow_select()
    return HttpResponse("finished")


class BroadExceptView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        try:
            slow_select()
        except Exception:
            return Response({"swallowed": True})
        return Response({"finished": True})


def writing_view(request):
    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMPORARY TABLE asgi_note (a INT)")
        request_deadline.time.now += 10
        cursor.execute("SELECT 1")
        cursor.execute("DROP TABLE asgi_note")
    return HttpResponse("finished")


def late_writing_view(request):
    request_deadline.time.now += 10
    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMPORARY TABLE asgi_late (a INT)")
    return HttpResponse("finished")


urlpatterns = [
    path("api/v1/plain/", plain_view),
    path("api/v1/drf/", BroadExceptView.as_view()),
    path("api/v1/writes/", writing_view),
    path("api/v1/writes-late/", late_writing_view),
]


def get(url):
    with override_settings(REQUEST_DEADLINES=True, ROOT_URLCONF=__name__):
        return async_to_sync(AsyncClient().get)(url, headers={"Origin": "https://app.mulearn.org"})


@pytest.mark.parametrize("url", ["/api/v1/plain/", "/api/v1/drf/"])
def test_a_slow_read_is_stopped_with_the_503_and_cors(clock, url):
    response = get(url)

    assert response.status_code == 503
    assert json.loads(response.content)["code"] == "platform.deadline_exceeded"
    assert response["Access-Control-Allow-Origin"] == "*"


def test_a_read_that_wrote_runs_to_the_end(clock):
    """The change is noted in the view's thread and still counts when its next SELECT is due."""
    response = get("/api/v1/writes/")

    assert response.status_code == 200
    assert response.content == b"finished"


def test_a_reads_first_write_due_after_the_deadline_isnt_made(clock):
    response = get("/api/v1/writes-late/")

    assert response.status_code == 503
    assert json.loads(response.content)["code"] == "platform.deadline_exceeded"
