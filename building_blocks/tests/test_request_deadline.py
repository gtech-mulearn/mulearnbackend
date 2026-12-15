"""The per-request deadline (issue 0033, building_blocks/request_deadline.py).

SQLite tier: the deadline and the wrapper's choices. MAX_EXECUTION_TIME itself is MySQL's, so
building_blocks/tests/mysql/test_request_deadline_mysql.py checks that MySQL stops a slow SELECT.
"""

import pytest
from django.core.exceptions import MiddlewareNotUsed
from django.db import OperationalError, connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from building_blocks import errors, request_deadline
from building_blocks.request_deadline import (
    ADMIN_DEADLINE_SECONDS,
    DEADLINE_SECONDS,
    DeadlineWrapper,
    RequestDeadlineExceeded,
    RequestDeadlineMiddleware,
    deadline_for,
    remaining,
    with_execution_time,
)

# No outer transaction; nothing to flush: building_blocks has no tables.
db = pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])


class Clock:
    """time.monotonic for the deadline module, moved by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(request_deadline.time, "monotonic", clock)
    return clock


def middleware(view):
    with override_settings(REQUEST_DEADLINES=True):
        return RequestDeadlineMiddleware(view)


def get(path="/api/v1/dashboard/task/list/"):
    return RequestFactory().get(path)


def run_sql(sql):
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall() if cursor.description else None


# Which deadline a path gets.


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/dashboard/task/list/",
        "/api/v1/dashboard/task/csv-preview/",
        "/api/v1/dashboard/user/",
        "/api/v1/public/landing-stats/",
        "/api/v1/dashboard/roles/",
        "/healthz/live",
        "/x/api/v1/dashboard/user/csv/",
        "/api/v1/dashboard/learningcircle/meeting/report/0b6e4c1e/",
        "/api/v1/dashboard/organisation/institutes/college/",
    ],
)
def test_an_app_path_has_9_seconds(path):
    assert deadline_for(path) == DEADLINE_SECONDS == 9


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/dashboard/karma-voucher/import/",
        "/api/v1/dashboard/karma-voucher/export/",
        "/api/v1/dashboard/organisation/import/",
        "/api/v1/dashboard/task/import/",
        "/api/v1/dashboard/task/csv/",
        "/api/v1/dashboard/user/csv/",
        "/api/v1/dashboard/roles/bulk-assign/",
        "/api/v1/dashboard/roles/bulk-assign/0b6e4c1e/",
        "/api/v1/dashboard/roles/bulk-assign-excel/",
        "/api/v1/dashboard/roles/csv/",
        "/api/v1/dashboard/ig/csv/",
        "/api/v1/dashboard/zonal/student-details/csv/",
        "/api/v1/dashboard/district/college-details/csv/",
        "/api/v1/dashboard/career-lab/hiring/csv/",
        "/api/v1/dashboard/achievement/bulk-issue/",
        "/api/v1/dashboard/achievement/bulk-issue/template/",
        "/api/v1/dashboard/achievement/bulk-claim/",
        "/api/v1/dashboard/media-content/bulk/import/",
        "/api/v1/dashboard/manage-interns/interns/import/",
        "/api/v1/dashboard/manage-interns/interns/export/",
        "/api/v1/dashboard/manage-interns/reviews/monthly/missing/export/",
        "/api/v1/dashboard/manage-interns/reviews/timesheets/missing/export/",
        "/api/v1/dashboard/campus/student-details/csv/",
        "/api/v1/dashboard/user/verification/csv/",
        "/api/v1/dashboard/organisation/institutes/college/csv/",
        "/api/v1/dashboard/learningcircle/meeting/report/export/0b6e4c1e/",
        "/api/v1/dashboard/company/impact-report/",
        "/api/v1/dashboard/company/impact-report/publish/",
        "/api/v1/dashboard/enabler/reports/",
    ],
)
def test_a_long_admin_path_has_29_seconds(path):
    assert deadline_for(path) == ADMIN_DEADLINE_SECONDS == 29


# The hint.


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1", "SELECT /*+ MAX_EXECUTION_TIME(2500) */ 1"),
        ("select id from user", "select /*+ MAX_EXECUTION_TIME(2500) */ id from user"),
        ("\n  SELECT `user`.`id` FROM `user`", "\n  SELECT /*+ MAX_EXECUTION_TIME(2500) */ `user`.`id` FROM `user`"),
    ],
)
def test_a_select_gets_the_time_left(sql, expected):
    assert with_execution_time(sql, 2500) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t (a) SELECT a FROM u",
        "UPDATE t SET a = 1",
        "DELETE FROM t WHERE a IN (SELECT a FROM u)",
        "WITH c AS (SELECT 1) SELECT * FROM c",
        "SELECT /*+ INDEX(t i) */ a FROM t",
        "SELECTED",
    ],
)
def test_other_statements_and_hinted_selects_are_left_alone(sql):
    assert with_execution_time(sql, 2500) == sql


def recording_execute(sent):
    def execute(sql, params, many, context):
        sent.append(sql)
        return "result"

    return execute


def test_on_mysql_the_wrapper_sends_the_milliseconds_left(clock):
    sent = []
    token = request_deadline._deadline.set(clock.now + 2.25)
    try:
        assert DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, {}) == "result"
    finally:
        request_deadline._deadline.reset(token)

    assert sent == ["SELECT /*+ MAX_EXECUTION_TIME(2250) */ 1"]


def test_with_under_a_millisecond_left_the_hint_still_asks_for_one(clock):
    sent = []
    token = request_deadline._deadline.set(clock.now + 0.0004)
    try:
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, {})
    finally:
        request_deadline._deadline.reset(token)

    assert sent == ["SELECT /*+ MAX_EXECUTION_TIME(1) */ 1"]


@pytest.mark.parametrize(
    ("vendor", "sql", "many"),
    [
        ("sqlite", "SELECT 1", False),
        ("mysql", "UPDATE t SET a = 1", False),
        ("mysql", "SELECT 1", True),
    ],
)
def test_the_wrapper_sends_other_statements_unchanged(clock, vendor, sql, many):
    sent = []
    token = request_deadline._deadline.set(clock.now + 5)
    try:
        DeadlineWrapper(vendor)(recording_execute(sent), sql, None, many, {})
    finally:
        request_deadline._deadline.reset(token)

    assert sent == [sql]


def test_mysqls_timeout_error_becomes_the_deadline_error(clock):
    def stopped(sql, params, many, context):
        raise OperationalError(3024, "Query execution was interrupted, maximum statement execution time exceeded")

    token = request_deadline._deadline.set(clock.now + 5)
    try:
        with pytest.raises(RequestDeadlineExceeded) as raised:
            DeadlineWrapper("mysql")(stopped, "SELECT 1", None, False, {})
    finally:
        request_deadline._deadline.reset(token)

    assert raised.value.__cause__.args[0] == 3024


def test_other_database_errors_pass_through(clock):
    def gone(sql, params, many, context):
        raise OperationalError(2006, "MySQL server has gone away")

    token = request_deadline._deadline.set(clock.now + 5)
    try:
        with pytest.raises(OperationalError) as raised:
            DeadlineWrapper("mysql")(gone, "SELECT 1", None, False, {})
    finally:
        request_deadline._deadline.reset(token)

    assert not isinstance(raised.value, RequestDeadlineExceeded) and raised.value.args[0] == 2006


def test_the_error_is_a_registered_503():
    assert errors.registry()["platform.deadline_exceeded"] is RequestDeadlineExceeded
    assert RequestDeadlineExceeded.http_status == 503


# The middleware.


def test_it_is_off_unless_request_deadlines_is_on():
    with override_settings(REQUEST_DEADLINES=False), pytest.raises(MiddlewareNotUsed):
        RequestDeadlineMiddleware(lambda request: HttpResponse())


@db
def test_a_select_within_the_deadline_runs(clock):
    def view(request):
        clock.now += DEADLINE_SECONDS - 0.5
        return HttpResponse(str(run_sql("SELECT 41 + 1")[0][0]))

    assert middleware(view)(get()).content == b"42"


@db
def test_a_select_after_the_deadline_isnt_sent(clock):
    def view(request):
        clock.now += DEADLINE_SECONDS
        run_sql("SELECT 1")

    with pytest.raises(RequestDeadlineExceeded):
        middleware(view)(get())


@db
def test_an_admin_path_has_until_29_seconds(clock):
    def view(request):
        clock.now += 20
        return HttpResponse(str(run_sql("SELECT 1")[0][0]))

    assert middleware(view)(get("/api/v1/dashboard/karma-voucher/import/")).content == b"1"


@db
def test_writes_after_the_deadline_still_run(clock):
    def view(request):
        run_sql("CREATE TEMP TABLE deadline_probe (a INTEGER)")
        clock.now += DEADLINE_SECONDS + 1
        run_sql("INSERT INTO deadline_probe (a) VALUES (7)")
        run_sql("UPDATE deadline_probe SET a = 8")
        return HttpResponse()

    middleware(view)(get())

    assert run_sql("SELECT a FROM deadline_probe") == [(8,)]
    run_sql("DROP TABLE deadline_probe")


@db
def test_outside_a_request_there_is_no_deadline(clock):
    def view(request):
        clock.now += DEADLINE_SECONDS + 1
        return HttpResponse()

    middleware(view)(get())
    clock.now += 3600

    assert remaining() is None
    assert run_sql("SELECT 1") == [(1,)]


@db
def test_the_deadline_ends_with_a_request_that_fails(clock):
    def view(request):
        raise ValueError("boom")

    with pytest.raises(ValueError):
        middleware(view)(get())

    assert remaining() is None


def test_a_module_view_answers_503_with_the_code(clock):
    from building_blocks.api import PublicAPIView

    class Slow(PublicAPIView):
        public_reason = "A test view."

        def get(self, request):
            clock.now += DEADLINE_SECONDS
            raise RequestDeadlineExceeded()

    response = middleware(Slow.as_view())(get())

    assert response.status_code == 503
    assert response.data["code"] == "platform.deadline_exceeded"
    assert remaining() is None
