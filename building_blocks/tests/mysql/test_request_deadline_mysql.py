"""MySQL stops a SELECT at the request's deadline (issue 0033, building_blocks/request_deadline.py).

The deadline is shortened to 1 s so the tests stay quick. A SLEEP() that is the whole query
returns 1 when MySQL interrupts it, without an error, so the slow query here sleeps per row.
"""

import re
import time

import pytest
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext

from building_blocks import request_deadline
from building_blocks.api import PublicAPIView
from building_blocks.request_deadline import RequestDeadlineExceeded, RequestDeadlineMiddleware

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])]

# Two rows, a second each.
SLOW_SELECT = "SELECT SLEEP(1) FROM (SELECT 1 AS n UNION ALL SELECT 2) AS two_rows"


@pytest.fixture(autouse=True)
def one_second(monkeypatch):
    monkeypatch.setattr(request_deadline, "DEADLINE_SECONDS", 1)


def middleware(view):
    with override_settings(REQUEST_DEADLINES=True):
        return RequestDeadlineMiddleware(view)


def get():
    return RequestFactory().get("/api/v1/dashboard/task/list/")


def run_sql(sql):
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall()


def test_mysql_stops_a_select_that_runs_past_the_deadline():
    def view(request):
        run_sql(SLOW_SELECT)
        return HttpResponse("finished")

    started = time.monotonic()
    with pytest.raises(RequestDeadlineExceeded) as raised:
        middleware(view)(get())

    assert time.monotonic() - started < 1.8
    assert raised.value.__cause__.args[0] == request_deadline.QUERY_TIMEOUT


def test_the_same_select_runs_to_the_end_outside_a_request():
    assert run_sql(SLOW_SELECT) == ((0,), (0,))


def test_a_fast_select_is_sent_with_the_time_left_and_answers():
    def view(request):
        with CaptureQueriesContext(connection) as queries:
            rows = run_sql("SELECT 6 * 7")
        return HttpResponse(f"{rows[0][0]}|{queries.captured_queries[-1]['sql']}")

    answer, sent = middleware(view)(get()).content.decode().split("|", 1)

    assert answer == "42"
    hint = re.fullmatch(r"SELECT /\*\+ MAX_EXECUTION_TIME\((\d+)\) \*/ 6 \* 7", sent)
    assert hint, sent
    assert 1 <= int(hint.group(1)) <= 1000


def test_a_module_view_answers_503_after_mysql_stops_its_select():
    class Slow(PublicAPIView):
        public_reason = "A test view."

        def get(self, request):
            run_sql(SLOW_SELECT)
            return self.ok({})

    response = middleware(Slow.as_view())(get())

    assert response.status_code == 503
    assert response.data["code"] == "platform.deadline_exceeded"
