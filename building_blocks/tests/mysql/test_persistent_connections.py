"""Persistent connections on MySQL (issue 0046, building_blocks/db_connections.py).

With CONN_MAX_AGE=60 a thread reuses its connection from one request to the next, and the health
check replaces one MySQL has dropped; with 0, the default, every request opens its own.

Requests go through Django's WSGIHandler, as gunicorn calls it, so request_started and
request_finished close or keep the connection as in production. Django's test client doesn't: it
disconnects close_old_connections around its requests.
"""

import io
import json

import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.db import connection, connections
from django.http import JsonResponse
from django.test import override_settings
from django.urls import path

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]


def connection_id(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT CONNECTION_ID()")
        return JsonResponse({"id": cursor.fetchone()[0]})


urlpatterns = [path("connection-id", connection_id)]


@pytest.fixture
def serve(monkeypatch):
    """GET /connection-id through the WSGI handler with the given CONN_MAX_AGE; the id the view's connection had."""
    handler = WSGIHandler()

    def serve_with(max_age):
        monkeypatch.setitem(connection.settings_dict, "CONN_MAX_AGE", max_age)
        environ = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/connection-id",
            "SERVER_NAME": "testserver",
            "SERVER_PORT": "80",
            "HTTP_HOST": "testserver",
            "wsgi.input": io.BytesIO(),
            "wsgi.errors": io.StringIO(),
            "wsgi.url_scheme": "http",
        }
        status = []
        with override_settings(ROOT_URLCONF=__name__):
            body = handler(environ, lambda line, headers: status.append(line))
            try:
                content = b"".join(body)
            finally:
                # gunicorn closes the response when it has sent it: that sends request_finished.
                body.close()
        assert status == ["200 OK"], content
        return json.loads(content)["id"]

    # Start without a connection, so the first request opens one under the CONN_MAX_AGE it sets.
    connection.close()
    yield serve_with
    connection.close()


def kill(connection_id):
    other = connections.create_connection("default")
    try:
        with other.cursor() as cursor:
            cursor.execute("KILL %s", [connection_id])
    finally:
        other.close()


def test_by_default_every_request_opens_its_own_connection(serve):
    first, second = serve(0), serve(0)

    assert first != second


def test_with_conn_max_age_a_thread_reuses_its_connection(serve):
    first, second, third = serve(60), serve(60), serve(60)

    assert first == second == third


def test_a_kept_connection_mysql_dropped_is_replaced_before_the_request_uses_it(serve):
    first = serve(60)
    kill(first)

    # Without CONN_HEALTH_CHECKS the view would get "MySQL server has gone away" and answer 500.
    second = serve(60)

    assert second != first
    assert serve(60) == second


def test_a_connection_left_in_a_transaction_isnt_kept(serve):
    first = serve(60)
    # As a request that fails mid-transaction leaves it: Django closes rather than reuses it.
    connection.set_autocommit(False)

    second = serve(60)

    assert second != first
