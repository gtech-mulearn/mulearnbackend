"""MySQL stops a SELECT at the request's deadline (issue 0033, building_blocks/request_deadline.py).

The deadline is shortened to 1 s so the tests stay quick. A SLEEP() that is the whole query
returns 1 when MySQL interrupts it, without an error, so the slow query here sleeps per row.
"""

import json
import re
import time

import pytest
from django.db import OperationalError, connection, connections
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext

from building_blocks import request_deadline
from building_blocks.api import PublicAPIView
from building_blocks.request_deadline import RequestDeadlineMiddleware

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

# Two rows, a second each.
SLOW_SELECT = "SELECT SLEEP(1) FROM (SELECT 1 AS n UNION ALL SELECT 2) AS two_rows"


@pytest.fixture(autouse=True)
def one_second(monkeypatch):
    monkeypatch.setattr(request_deadline, "DEADLINE_SECONDS", 1)


def middleware(view):
    with override_settings(REQUEST_DEADLINES=True):
        return RequestDeadlineMiddleware(view)


def make(method="get"):
    return getattr(RequestFactory(), method)("/api/v1/dashboard/task/list/")


def run_sql(sql):
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall()


def stopped(response):
    return response.status_code == 503 and json.loads(response.content)["code"] == "platform.deadline_exceeded"


def test_mysql_stops_a_select_that_runs_past_the_deadline():
    def view(request):
        run_sql(SLOW_SELECT)
        return HttpResponse("finished")

    started = time.monotonic()
    response = middleware(view)(make())

    assert time.monotonic() - started < 1.8
    assert stopped(response)


@pytest.mark.parametrize(
    "sql",
    [
        f"{SLOW_SELECT} UNION ALL SELECT 1",
        f"({SLOW_SELECT}) UNION ALL (SELECT 1)",
        f"(({SLOW_SELECT}))",
    ],
    ids=["union", "union-in-parentheses", "nested-parentheses"],
)
def test_mysql_stops_a_union_or_parenthesised_select_too(sql):
    """Each is a read: it gets the time left and is stopped, never taken for a change and run on."""

    def view(request):
        run_sql(sql)
        return HttpResponse("finished")

    started = time.monotonic()
    response = middleware(view)(make())

    assert time.monotonic() - started < 1.8
    assert stopped(response)


def test_the_same_select_runs_to_the_end_outside_a_request():
    assert run_sql(SLOW_SELECT) == ((0,), (0,))


def test_the_same_select_runs_to_the_end_in_a_post():
    def view(request):
        return HttpResponse(str(run_sql(SLOW_SELECT)))

    response = middleware(view)(make("post"))

    assert response.status_code == 200
    assert response.content == b"((0,), (0,))"


def test_a_select_with_its_own_hint_keeps_its_own_timeout_error():
    def view(request):
        run_sql("SELECT /*+ MAX_EXECUTION_TIME(300) */ SLEEP(1) FROM (SELECT 1 AS n UNION ALL SELECT 2) AS two_rows")
        return HttpResponse("finished")

    with pytest.raises(OperationalError) as raised:
        middleware(view)(make())

    assert raised.value.args[0] == request_deadline.QUERY_TIMEOUT


def test_a_fast_select_is_sent_with_the_time_left_and_answers():
    def view(request):
        with CaptureQueriesContext(connection) as queries:
            rows = run_sql("SELECT 6 * 7")
        return HttpResponse(f"{rows[0][0]}|{queries.captured_queries[-1]['sql']}")

    answer, sent = middleware(view)(make()).content.decode().split("|", 1)

    assert answer == "42"
    hint = re.fullmatch(r"SELECT /\*\+ MAX_EXECUTION_TIME\((\d+)\) \*/ 6 \* 7", sent)
    assert hint, sent
    assert 1 <= int(hint.group(1)) <= 1000


def test_a_connection_opened_with_no_time_left_is_still_set_up_in_full():
    """connect() asks MySQL for its version and settings. Stopping that would leave a connection
    half set up, which a persistent connection (issue 0046) would go on using."""
    db = connections["default"]  # the wrapper itself: `connection` is a proxy to it
    db.close()
    # A new thread's connection: connect() must ask MySQL for its version and settings again.
    db.__dict__.pop("mysql_server_data", None)
    db.features.__dict__.pop("is_sql_auto_is_null_enabled", None)
    asked = []

    def note(execute, sql, params, many, context):
        asked.append(sql)
        return execute(sql, params, many, context)

    def view(request):
        time.sleep(1.05)
        run_sql("SELECT 1")
        return HttpResponse("finished")

    with db.execute_wrapper(note):
        response = middleware(view)(make())

    assert stopped(response)
    assert any("VERSION()" in sql for sql in asked), asked  # the test reached connect()'s own query
    assert request_deadline._is_set_up(db)
    assert "mysql_server_data" in db.__dict__


def test_a_module_view_answers_503_after_mysql_stops_its_select():
    class Slow(PublicAPIView):
        public_reason = "A test view."

        def get(self, request):
            run_sql(SLOW_SELECT)
            return self.ok({})

    assert stopped(middleware(Slow.as_view())(make()))
