"""The per-request deadline (issue 0033, building_blocks/request_deadline.py).

SQLite tier: which requests are stopped and when, the wrapper's choices, the outbound timeouts, and
the 503 through the whole middleware stack. MAX_EXECUTION_TIME itself is MySQL's, so
building_blocks/tests/mysql/test_request_deadline_mysql.py checks that MySQL stops a slow SELECT.
"""

import json
from contextlib import contextmanager

import pytest
from django.core.exceptions import MiddlewareNotUsed
from django.db import OperationalError, connection
from django.db.backends.signals import connection_created
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

from building_blocks import errors, request_deadline
from building_blocks.request_deadline import (
    ADMIN_DEADLINE_SECONDS,
    DEADLINE_SECONDS,
    DeadlineExceeded,
    DeadlineWrapper,
    RequestDeadlineMiddleware,
    RequestStopped,
    deadline_for,
    pass_through_timeout,
    queued_seconds,
    raise_if_out_of_time,
    read_timeout,
    remaining,
    time_to_stop,
    with_execution_time,
)

# No outer transaction; nothing to flush: building_blocks has no tables.
db = pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])

WALL = 1_765_800_000.0


class FakeTime:
    """The deadline module's clocks, moved by hand: ``now`` is monotonic, ``wall`` the epoch time."""

    def __init__(self):
        self.now = 1000.0
        self.wall = WALL

    def monotonic(self):
        return self.now

    def time(self):
        return self.wall

    def advance(self, seconds):
        self.now += seconds
        self.wall += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = FakeTime()
    monkeypatch.setattr(request_deadline, "time", clock)
    return clock


@contextmanager
def budget(clock, left, *, stoppable=True, changed=False):
    """This context as inside a request with ``left`` seconds to go."""
    token = request_deadline._budget.set(
        request_deadline._Budget(ends_at=clock.now + left, stoppable=stoppable, changed=changed)
    )
    try:
        yield request_deadline._budget.get()
    finally:
        request_deadline._budget.reset(token)


def middleware(view):
    with override_settings(REQUEST_DEADLINES=True):
        return RequestDeadlineMiddleware(view)


def make(method="get", path="/api/v1/dashboard/task/list/", **headers):
    return getattr(RequestFactory(), method)(path, **headers)


def run_sql(sql):
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall() if cursor.description else None


def body(response):
    return json.loads(response.content)


def stopped(response):
    return response.status_code == 503 and body(response)["code"] == "platform.deadline_exceeded"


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
        "/api/v1/public/college-wise-lc-report/csv/",
        "/api/v1/public/lc-report/",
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
        "/api/v1/public/lc-report/csv/",
        "/api/v1/public/lc-enrollment/csv/",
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
        # Django's combined queries on MySQL: one hint after the first SELECT holds the statement.
        (
            "(SELECT a FROM t) UNION ALL (SELECT a FROM u)",
            "(SELECT /*+ MAX_EXECUTION_TIME(2500) */ a FROM t) UNION ALL (SELECT a FROM u)",
        ),
        ("( ( SELECT 1) UNION (SELECT 2))", "( ( SELECT /*+ MAX_EXECUTION_TIME(2500) */ 1) UNION (SELECT 2))"),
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


# The wrapper.


class FakeConnection:
    """A database connection with a DB-API connection of its own, as Django's wrappers have."""

    def __init__(self):
        self.connection = object()


def ready():
    """An execute wrapper's context, on a connection Django has finished setting up."""
    fake = FakeConnection()
    connection_created.send(sender=type(fake), connection=fake)
    return {"connection": fake}


def recording_execute(sent):
    def execute(sql, params, many, context):
        sent.append(sql)
        return "result"

    return execute


def test_on_mysql_the_wrapper_sends_the_milliseconds_left(clock):
    sent = []
    with budget(clock, 2.25):
        assert DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready()) == "result"

    assert sent == ["SELECT /*+ MAX_EXECUTION_TIME(2250) */ 1"]


def test_with_under_a_millisecond_left_the_hint_still_asks_for_one(clock):
    sent = []
    with budget(clock, 0.0004):
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())

    assert sent == ["SELECT /*+ MAX_EXECUTION_TIME(1) */ 1"]


def test_sqlite_has_no_hint(clock):
    sent = []
    with budget(clock, 5):
        DeadlineWrapper("sqlite")(recording_execute(sent), "SELECT 1", None, False, ready())

    assert sent == ["SELECT 1"]


def test_outside_a_request_nothing_is_changed_or_stopped(clock):
    sent = []
    DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())

    assert sent == ["SELECT 1"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "  select 1",
        "SHOW TABLES",
        "SET NAMES utf8mb4",
        "SAVEPOINT s1",
        "RELEASE SAVEPOINT s1",
        "ROLLBACK TO SAVEPOINT s1",
        "EXPLAIN SELECT 1",
        "DESCRIBE t",
        "(SELECT a FROM t) UNION ALL (SELECT a FROM u)",
        " ((SELECT 1))",
    ],
)
def test_statements_that_change_nothing_leave_the_request_stoppable(clock, sql):
    with budget(clock, 5) as state:
        DeadlineWrapper("mysql")(recording_execute([]), sql, None, False, ready())

    assert state.changed is False


@pytest.mark.parametrize(
    ("sql", "many"),
    [
        ("INSERT INTO t (a) VALUES (1)", False),
        ("UPDATE t SET a = 1", False),
        ("DELETE FROM t", False),
        ("REPLACE INTO t (a) VALUES (1)", False),
        ("CALL refresh_stats()", False),
        ("WITH c AS (SELECT 1) UPDATE t SET a = 1", False),
        ("CREATE TEMPORARY TABLE t (a INT)", False),
        ("LOCK TABLES t WRITE", False),
        ("/* a comment first */ SELECT 1", False),
        ("(INSERT INTO t (a) VALUES (1))", False),
        ("SELECT 1", True),
    ],
)
def test_any_other_statement_is_a_change(clock, sql, many):
    sent = []
    with budget(clock, 0.001) as state:
        DeadlineWrapper("mysql")(recording_execute(sent), sql, None, many, ready())

    assert state.changed is True
    assert sent == [sql]


@pytest.mark.parametrize(("sql", "many"), [("INSERT INTO t (a) VALUES (1)", False), ("SELECT 1", True)])
def test_a_reads_first_change_due_after_the_deadline_isnt_sent(clock, sql, many):
    """Nothing has happened yet, and nginx has stopped waiting: stopping is still safe."""
    sent = []
    with budget(clock, 0) as state, pytest.raises(RequestStopped):
        DeadlineWrapper("mysql")(recording_execute(sent), sql, None, many, ready())

    assert sent == []
    assert state.changed is False


@pytest.mark.parametrize(("stoppable", "changed"), [(False, False), (True, True)])
def test_past_the_deadline_a_write_requests_change_or_a_later_change_still_runs(clock, stoppable, changed):
    sent = []
    with budget(clock, -5, stoppable=stoppable, changed=changed) as state:
        DeadlineWrapper("mysql")(recording_execute(sent), "UPDATE t SET a = 1", None, False, ready())

    assert sent == ["UPDATE t SET a = 1"]
    assert state.changed is True


def test_a_change_while_django_sets_up_a_connection_is_never_stopped(clock):
    sent = []
    with budget(clock, -5) as state:
        DeadlineWrapper("mysql")(recording_execute(sent), "CALL setup()", None, False, {"connection": FakeConnection()})

    assert sent == ["CALL setup()"]
    assert state.changed is True


def test_after_a_change_a_select_past_the_deadline_runs_without_a_hint(clock):
    sent = []
    with budget(clock, -5, changed=True):
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())

    assert sent == ["SELECT 1"]


def test_a_request_that_cant_be_stopped_sends_its_selects_without_a_hint(clock):
    sent = []
    with budget(clock, -5, stoppable=False):
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())

    assert sent == ["SELECT 1"]


def test_a_select_due_after_the_deadline_isnt_sent(clock):
    sent = []
    with budget(clock, 0), pytest.raises(RequestStopped):
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())

    assert sent == []


def test_a_select_while_django_sets_up_a_connection_is_never_stopped(clock):
    """connect() asks MySQL for its version and settings; a stop there would leave it half set up."""
    sent = []
    setting_up = {"connection": FakeConnection()}
    with budget(clock, 0) as state:
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT VERSION(), @@sql_mode", None, False, setting_up)

    assert sent == ["SELECT VERSION(), @@sql_mode"]
    assert state.changed is False


def test_once_set_up_the_same_connection_is_held_to_the_deadline_again(clock):
    fake = FakeConnection()
    context = {"connection": fake}
    connection_created.send(sender=FakeConnection, connection=fake)

    with budget(clock, 0), pytest.raises(RequestStopped):
        DeadlineWrapper("mysql")(recording_execute([]), "SELECT 1", None, False, context)


def test_a_reconnected_connection_is_setting_up_until_django_says_it_is_done(clock):
    context = ready()
    context["connection"].connection = object()  # closed, then connect() began again
    sent = []

    with budget(clock, 0):
        DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, context)

    assert sent == ["SELECT 1"]


@db
def test_djangos_own_connections_count_as_set_up_once_connected():
    connection.close()
    connection.ensure_connection()

    assert request_deadline._is_set_up(connection)


def test_mysql_stopping_our_hint_stops_the_request(clock):
    def interrupted(sql, params, many, context):
        raise OperationalError(3024, "Query execution was interrupted, maximum statement execution time exceeded")

    with budget(clock, 5), pytest.raises(RequestStopped) as raised:
        DeadlineWrapper("mysql")(interrupted, "SELECT 1", None, False, ready())

    assert raised.value.__cause__.args[0] == 3024


def test_a_select_with_its_own_hint_keeps_its_timeout_error(clock):
    def interrupted(sql, params, many, context):
        raise OperationalError(3024, "Query execution was interrupted, maximum statement execution time exceeded")

    with budget(clock, 5), pytest.raises(OperationalError) as raised:
        DeadlineWrapper("mysql")(interrupted, "SELECT /*+ MAX_EXECUTION_TIME(50) */ 1", None, False, ready())

    assert raised.value.args[0] == 3024


def test_other_database_errors_pass_through(clock):
    def gone(sql, params, many, context):
        raise OperationalError(2006, "MySQL server has gone away")

    with budget(clock, 5), pytest.raises(OperationalError) as raised:
        DeadlineWrapper("mysql")(gone, "SELECT 1", None, False, ready())

    assert raised.value.args[0] == 2006


# Marking a change made outside the database.


def test_a_change_marked_with_time_left_makes_the_request_run_to_the_end(clock):
    with budget(clock, 0.5) as state:
        request_deadline.changed_something()

        assert time_to_stop() is None

    assert state.changed is True


def test_a_change_marked_past_the_deadline_stops_a_read_before_the_call(clock):
    with budget(clock, 0) as state, pytest.raises(RequestStopped):
        request_deadline.changed_something()

    assert state.changed is False


@pytest.mark.parametrize(("stoppable", "changed"), [(False, False), (True, True)])
def test_a_change_marked_past_the_deadline_in_a_write_or_after_a_change_is_noted(clock, stoppable, changed):
    with budget(clock, -1, stoppable=stoppable, changed=changed) as state:
        request_deadline.changed_something()

    assert state.changed is True


def test_outside_a_request_marking_a_change_does_nothing(clock):
    request_deadline.changed_something()

    assert remaining() is None


# Filling a shared cache.


class FakeClaims:
    """The default cache, where request_deadline.filling() claims: add(), get() and delete(), or down."""

    def __init__(self):
        self.keys = {}
        self.calls = []
        self.down = False
        self.delete_fails = False

    def add(self, key, value, timeout=None):
        self.calls.append(("add", key, timeout))
        if self.down:
            raise ConnectionError("cache Redis down")
        if key in self.keys:
            return False
        self.keys[key] = value
        return True

    def get(self, key):
        self.calls.append(("get", key))
        if self.down:
            raise ConnectionError("cache Redis down")
        return self.keys.get(key)

    def delete(self, key):
        self.calls.append(("delete", key))
        if self.down or self.delete_fails:
            raise ConnectionError("cache Redis down")
        self.keys.pop(key, None)


@pytest.fixture
def fills(monkeypatch):
    fake = FakeClaims()
    monkeypatch.setattr(request_deadline, "_claims", lambda: fake)
    return fake


CLAIM = "deadline-fill:board"
FILL = request_deadline.FILL_SECONDS


def test_the_request_filling_a_shared_cache_gets_the_fills_time_for_the_build(clock, fills):
    sent = []
    with budget(clock, 1) as state:
        with request_deadline.filling("board") as claimed:
            assert list(fills.keys) == [CLAIM]
            clock.advance(5)
            # Past the request's deadline, its SELECTs carry the fill's time left instead.
            DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())
            assert time_to_stop() == FILL - 5
            assert read_timeout(10) == 10
            assert read_timeout(90) == FILL - 5
            assert pass_through_timeout(10) == 10
            raise_if_out_of_time()
            raise_if_out_of_time(pass_through=True)

        assert claimed is True
        assert state.changed is False
        assert state.filling == 0
        # The cache is stored: from here the request is held to its deadline again.
        with pytest.raises(RequestStopped):
            DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 2", None, False, ready())

    assert sent == [f"SELECT /*+ MAX_EXECUTION_TIME({(FILL - 5) * 1000}) */ 1"]
    assert fills.calls == [
        ("add", CLAIM, request_deadline.FILL_CLAIM_SECONDS),
        ("get", CLAIM),
        ("delete", CLAIM),
    ]
    assert fills.keys == {}


def test_a_fill_that_runs_out_of_its_time_is_stopped_and_lets_go(clock, fills):
    sent = []
    with budget(clock, 1) as state:
        with pytest.raises(RequestStopped), request_deadline.filling("board"):
            clock.advance(FILL)
            DeadlineWrapper("mysql")(recording_execute(sent), "SELECT 1", None, False, ready())

        assert state.filling == 0
        with pytest.raises(RequestStopped):
            raise_if_out_of_time()

    assert sent == []
    assert fills.keys == {}


@pytest.mark.parametrize("check", ["changed_something", "raise_if_out_of_time", "read_timeout"])
def test_every_check_holds_a_fill_to_its_time(clock, fills, check):
    calls = {
        "changed_something": request_deadline.changed_something,
        "raise_if_out_of_time": raise_if_out_of_time,
        "read_timeout": lambda: read_timeout(10),
    }
    with budget(clock, 1) as state, request_deadline.filling("board"):
        clock.advance(FILL - 1)
        calls[check]()
        clock.advance(1)
        if check == "changed_something":
            # A change made runs to the end: no longer held to the fill's time.
            calls[check]()
            assert state.changed is True
        else:
            with pytest.raises(RequestStopped):
                calls[check]()


def test_a_first_change_after_the_fills_time_is_stopped(clock, fills):
    # Nothing has happened yet, and the build's time is up: stopping it leaves nothing half done.
    with budget(clock, 1) as state, request_deadline.filling("board"):
        clock.advance(FILL)
        with pytest.raises(RequestStopped):
            request_deadline.changed_something()

        assert state.changed is False


def test_a_claim_outlasts_the_fill_it_guards():
    # A fill's SQL is stopped FILL_SECONDS after its claim: before the claim lapses, so a second
    # request can't claim the cache while the first still runs its SQL.
    assert FILL < request_deadline.FILL_CLAIM_SECONDS


def test_a_request_lets_go_only_of_its_own_claim(clock, fills):
    with budget(clock, 1):
        with request_deadline.filling("board"):
            # Python work between statements isn't held to the fill's time: the claim lapsed, or was
            # evicted, and another request claimed the fill.
            clock.advance(request_deadline.FILL_CLAIM_SECONDS)
            fills.keys[CLAIM] = "another request's token"

    assert fills.keys == {CLAIM: "another request's token"}
    assert ("delete", CLAIM) not in fills.calls


def test_a_request_lets_go_of_its_own_claim_however_long_it_held_it(clock, fills):
    with budget(clock, 1), request_deadline.filling("board"):
        clock.advance(request_deadline.FILL_CLAIM_SECONDS - 0.5)

    assert fills.keys == {}


def test_each_claim_has_its_own_token(clock, fills):
    tokens = []
    for _ in range(2):
        with budget(clock, 1), request_deadline.filling("board"):
            tokens.append(fills.keys[CLAIM])

    assert len(set(tokens)) == 2 and all(isinstance(token, str) and len(token) >= 32 for token in tokens)


def test_a_change_during_a_fill_past_the_deadline_is_made(clock, fills):
    sent = []
    with budget(clock, 1) as state, request_deadline.filling("board"):
        clock.advance(5)
        DeadlineWrapper("mysql")(recording_execute(sent), "INSERT INTO t (a) VALUES (1)", None, False, ready())
        request_deadline.changed_something()

    assert sent == ["INSERT INTO t (a) VALUES (1)"]
    assert state.changed is True


def test_while_another_request_fills_it_a_miss_builds_and_can_be_stopped(clock, fills):
    fills.keys[CLAIM] = "another request's token"
    with budget(clock, 1) as state:
        with request_deadline.filling("board") as claimed:
            assert time_to_stop() == 1

        assert claimed is False
        assert state.filled is False

    assert fills.keys == {CLAIM: "another request's token"}  # the other request's claim is left alone
    assert ("delete", CLAIM) not in fills.calls


def test_with_the_cache_down_no_request_claims_a_fill(clock, fills):
    """A build that can't be stored mustn't outlive the deadline."""
    fills.down = True
    with budget(clock, 1), request_deadline.filling("board") as claimed:
        assert time_to_stop() == 1

    assert claimed is False
    assert fills.calls == [("add", CLAIM, request_deadline.FILL_CLAIM_SECONDS)]


def test_fills_are_claimed_in_the_cache_they_are_stored_in_not_the_state_redis(monkeypatch):
    from building_blocks import cache as redis_roles

    class StateUp:
        """An up state Redis: any use of it is recorded, not raised, so nothing can swallow it."""

        def __init__(self):
            self.calls = []

        def __getattr__(self, name):
            return lambda *args, **kwargs: self.calls.append(name)

    state_up = StateUp()
    monkeypatch.setattr(redis_roles, "state", state_up)
    # Nothing listens on port 1: the default alias ignores the error, as in production (ADR-043).
    down = redis_roles.redis_caches("redis://127.0.0.1:1/1", "redis://127.0.0.1:1/2")
    with override_settings(CACHES=down):
        assert request_deadline._claims().add("probe", 1) is None
        assert request_deadline._claim_fill("board") is None

    assert state_up.calls == []


def test_the_claims_are_the_default_cache():
    from django.core.cache import caches

    assert request_deadline._claims() is caches["default"]


@pytest.mark.parametrize(("stoppable", "changed"), [(False, False), (True, True)])
def test_a_request_that_cant_be_stopped_claims_nothing(clock, fills, stoppable, changed):
    with budget(clock, 1, stoppable=stoppable, changed=changed), request_deadline.filling("board") as claimed:
        pass

    assert claimed is False
    assert fills.calls == []


def test_outside_a_request_a_fill_claims_nothing(clock, fills):
    with request_deadline.filling("board") as claimed:
        pass

    assert claimed is False
    assert fills.calls == []


def test_a_fill_inside_a_fill_claims_nothing_more(clock, fills):
    with budget(clock, 1), request_deadline.filling("outer"), request_deadline.filling("inner") as inner:
        assert inner is False

    assert fills.calls == [
        ("add", "deadline-fill:outer", request_deadline.FILL_CLAIM_SECONDS),
        ("get", "deadline-fill:outer"),
        ("delete", "deadline-fill:outer"),
    ]


def test_a_fill_due_after_the_deadline_isnt_started(clock, fills):
    built = []
    with budget(clock, 0), pytest.raises(RequestStopped), request_deadline.filling("board"):
        built.append(True)

    assert built == []
    assert fills.calls == []


def test_the_claim_is_let_go_when_the_build_fails(clock, fills):
    with budget(clock, 1) as state:
        with pytest.raises(ValueError), request_deadline.filling("board"):
            raise ValueError("the build failed")

        assert state.filling == 0
        assert time_to_stop() == 1

    assert fills.keys == {}


def test_a_claim_that_cant_be_let_go_lapses_on_its_own(clock, fills, caplog):
    fills.delete_fails = True
    with budget(clock, 1), request_deadline.filling("board") as claimed:
        pass

    assert claimed is True
    assert list(fills.keys) == [CLAIM]
    assert "Couldn't let go of the claim to fill board (ConnectionError); it lapses after 90 s" in caplog.text


def test_the_stop_is_not_an_exception_so_except_exception_cant_catch_it():
    assert issubclass(RequestStopped, BaseException)
    assert not issubclass(RequestStopped, Exception)


def test_the_answer_is_a_registered_503():
    assert errors.registry()["platform.deadline_exceeded"] is DeadlineExceeded
    assert DeadlineExceeded.http_status == 503


# Outbound timeouts.


def test_outside_a_request_outbound_timeouts_are_unchanged(clock):
    timeout = (5, 30)

    assert read_timeout(timeout) is timeout
    assert pass_through_timeout(timeout) is timeout


@pytest.mark.parametrize(
    ("timeout", "shortened"),
    [((5, 30), (3, 3)), ((2, 5), (2, 3)), (7, 3), (2, 2), (None, 3)],
)
def test_a_read_gets_no_more_than_the_time_left(clock, timeout, shortened):
    with budget(clock, 3):
        assert read_timeout(timeout) == shortened


def test_a_read_with_no_time_left_stops_the_request(clock):
    with budget(clock, 0), pytest.raises(RequestStopped):
        read_timeout((5, 30))


@pytest.mark.parametrize(("stoppable", "changed"), [(False, False), (True, True)])
def test_a_read_in_a_request_that_cant_be_stopped_keeps_its_timeout(clock, stoppable, changed):
    timeout = (5, 30)
    with budget(clock, -1, stoppable=stoppable, changed=changed):
        assert read_timeout(timeout) is timeout
        assert time_to_stop() is None


def test_a_pass_through_call_gets_no_more_than_the_time_left_in_any_method(clock):
    with budget(clock, 4, stoppable=False):
        assert pass_through_timeout((5, 30)) == (4, 4)


def test_a_pass_through_call_with_no_time_left_isnt_made(clock):
    with budget(clock, -1, stoppable=False), pytest.raises(RequestStopped):
        pass_through_timeout((5, 30))


def test_after_a_change_a_pass_through_call_keeps_its_timeout(clock):
    timeout = (5, 30)
    with budget(clock, -1, stoppable=False, changed=True):
        assert pass_through_timeout(timeout) is timeout


# After a shortened call fails.


@pytest.mark.parametrize("pass_through", [False, True])
def test_a_failed_call_in_a_stoppable_request_out_of_time_stops_it(clock, pass_through):
    with budget(clock, 0), pytest.raises(RequestStopped):
        raise_if_out_of_time(pass_through=pass_through)


def test_a_failed_pass_through_call_out_of_time_stops_any_method(clock):
    with budget(clock, -0.5, stoppable=False), pytest.raises(RequestStopped):
        raise_if_out_of_time(pass_through=True)


@pytest.mark.parametrize(
    ("left", "stoppable", "changed", "pass_through"),
    [
        (0.5, True, False, False),  # time left: the call failed on its own
        (0.5, False, False, True),
        (-1, False, False, False),  # a read in a POST isn't shortened, so its failure is its own
        (-1, True, True, False),  # after a change the request runs to the end
        (-1, False, True, True),
    ],
)
def test_otherwise_the_view_handles_the_failure_itself(clock, left, stoppable, changed, pass_through):
    with budget(clock, left, stoppable=stoppable, changed=changed):
        raise_if_out_of_time(pass_through=pass_through)


def test_outside_a_request_a_failed_call_is_the_views_to_handle(clock):
    raise_if_out_of_time()
    raise_if_out_of_time(pass_through=True)


# The time a request waited before Django saw it.


@pytest.mark.parametrize(
    ("header", "queued"),
    [
        (f"t={WALL - 5:.3f}", 5),
        (f"{WALL - 5:.3f}", 5),
        (f"t={WALL:.3f}", 0),
        (None, 0),
        ("", 0),
        ("t=soon", 0),
        ("t=nan", 0),
        ("t=inf", 0),
        ("t=-inf", 0),
        (f"t={WALL + 30:.3f}", 0),
        # However long ago: gunicorn still runs a request it took from its queue after nginx gave up.
        (f"t={WALL - 61:.3f}", 61),
        (f"t={WALL - 3600:.3f}", 3600),
    ],
)
def test_queued_seconds_come_from_nginxs_header(clock, header, queued):
    request = make(**({"HTTP_X_REQUEST_START": header} if header is not None else {}))

    assert queued_seconds(request) == pytest.approx(queued)


# The middleware.


def test_it_is_off_unless_request_deadlines_is_on():
    with override_settings(REQUEST_DEADLINES=False), pytest.raises(MiddlewareNotUsed):
        RequestDeadlineMiddleware(lambda request: HttpResponse())


@db
def test_a_select_within_the_deadline_runs(clock):
    def view(request):
        clock.advance(DEADLINE_SECONDS - 0.5)
        return HttpResponse(str(run_sql("SELECT 41 + 1")[0][0]))

    assert middleware(view)(make()).content == b"42"


@db
@pytest.mark.parametrize("method", ["get", "head"])
def test_a_read_only_request_is_stopped_at_its_deadline_with_a_503(clock, method):
    def view(request):
        clock.advance(DEADLINE_SECONDS)
        run_sql("SELECT 1")
        return HttpResponse("finished")

    response = middleware(view)(make(method))

    assert stopped(response)
    assert response["Cache-Control"] == "no-store"
    assert body(response)["hasError"] is True
    assert remaining() is None


@db
def test_except_exception_cant_swallow_the_stop_and_take_the_other_branch(clock):
    """Legacy code like `try: row = get() except Exception: create()` must not create on a stop."""
    caught = []

    def view(request):
        clock.advance(DEADLINE_SECONDS)
        try:
            run_sql("SELECT 1")
        except Exception as error:  # noqa: BLE001 - the legacy pattern under test
            caught.append(error)
            run_sql("CREATE TEMP TABLE deadline_wrong_branch (a INTEGER)")
        return HttpResponse("finished")

    response = middleware(view)(make())

    assert stopped(response)
    assert caught == []
    assert run_sql("SELECT name FROM sqlite_temp_master WHERE name = 'deadline_wrong_branch'") == []


@db
def test_a_drf_view_with_a_broad_except_still_answers_503(clock):
    class Legacy(APIView):
        authentication_classes = []
        permission_classes = []

        def get(self, request):
            clock.advance(DEADLINE_SECONDS)
            try:
                run_sql("SELECT 1")
            except Exception:  # noqa: BLE001 - the legacy pattern under test
                return Response({"swallowed": True})
            return Response({"finished": True})

    assert stopped(middleware(Legacy.as_view())(make()))


@db
def test_a_read_only_request_that_has_written_runs_to_the_end(clock):
    def view(request):
        run_sql("CREATE TEMP TABLE deadline_probe (a INTEGER)")
        run_sql("INSERT INTO deadline_probe (a) VALUES (7)")
        clock.advance(DEADLINE_SECONDS + 5)
        run_sql("UPDATE deadline_probe SET a = 8")
        return HttpResponse(str(run_sql("SELECT a FROM deadline_probe")[0][0]))

    response = middleware(view)(make())

    assert response.content == b"8"
    run_sql("DROP TABLE deadline_probe")


@db
@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_a_request_that_may_change_data_is_never_stopped(clock, method):
    """A step-by-step write (like the Intern bulk assign) must never stop between two users."""

    def view(request):
        clock.advance(DEADLINE_SECONDS + 5)
        return HttpResponse(str(run_sql("SELECT 41 + 1")[0][0]))

    assert middleware(view)(make(method)).content == b"42"


@db
def test_an_admin_path_has_until_29_seconds(clock):
    def view(request):
        clock.advance(20)
        return HttpResponse(str(run_sql("SELECT 1")[0][0]))

    assert middleware(view)(make(path="/api/v1/dashboard/karma-voucher/export/")).content == b"1"


@db
def test_time_spent_waiting_before_django_counts(clock):
    def view(request):
        clock.advance(DEADLINE_SECONDS - 5 + 0.5)
        run_sql("SELECT 1")
        return HttpResponse("finished")

    response = middleware(view)(make(HTTP_X_REQUEST_START=f"t={clock.wall - 5:.3f}"))

    assert stopped(response)


@db
@pytest.mark.parametrize("method", ["get", "post", "delete"])
@pytest.mark.parametrize("waited", [DEADLINE_SECONDS, 12, 75, 600])
def test_a_request_that_waited_past_its_deadline_is_refused_before_it_starts(clock, caplog, method, waited):
    """nginx has given up on it, so running even a write now would only overlap the client's retry."""
    ran = []

    def view(request):
        ran.append(True)
        return HttpResponse("finished")

    response = middleware(view)(make(method, HTTP_X_REQUEST_START=f"t={clock.wall - waited:.3f}"))

    assert ran == []
    assert stopped(response)
    assert response["Cache-Control"] == "no-store"
    assert remaining() is None
    assert f"waited {waited:.1f} s for a thread" in caplog.text


@db
def test_a_post_with_time_left_when_it_starts_runs_to_the_end(clock):
    def view(request):
        clock.advance(5)
        return HttpResponse(str(run_sql("SELECT 41 + 1")[0][0]))

    response = middleware(view)(make("post", HTTP_X_REQUEST_START=f"t={clock.wall - 8.5:.3f}"))

    assert response.content == b"42"


@db
def test_a_write_that_runs_past_its_deadline_is_logged(clock, caplog):
    def view(request):
        run_sql("CREATE TEMP TABLE deadline_overrun (a INTEGER)")
        clock.advance(DEADLINE_SECONDS + 3)
        return HttpResponse("written")

    response = middleware(view)(make("post"))

    assert response.content == b"written"
    assert "POST /api/v1/dashboard/task/list/ ran 3.0 s past its 9 s deadline after changing something" in caplog.text
    run_sql("DROP TABLE deadline_overrun")


def test_a_read_that_filled_a_shared_cache_past_its_deadline_is_logged_as_one(clock, caplog, fills):
    def view(request):
        with request_deadline.filling("board"):
            clock.advance(DEADLINE_SECONDS + 3)
        return HttpResponse("filled")

    response = middleware(view)(make())

    assert response.content == b"filled"
    assert (
        "GET /api/v1/dashboard/task/list/ ran 3.0 s past its 9 s deadline after filling a shared cache" in caplog.text
    )


@db
def test_a_request_within_its_deadline_logs_nothing(clock, caplog):
    def view(request):
        clock.advance(DEADLINE_SECONDS - 0.5)
        return HttpResponse(str(run_sql("SELECT 1")[0][0]))

    middleware(view)(make())

    assert "deadline" not in caplog.text


@db
def test_outside_a_request_there_is_no_deadline(clock):
    def view(request):
        clock.advance(DEADLINE_SECONDS + 1)
        return HttpResponse()

    middleware(view)(make())
    clock.advance(3600)

    assert remaining() is None
    assert run_sql("SELECT 1") == [(1,)]


@db
def test_the_deadline_ends_with_a_request_that_fails(clock):
    def view(request):
        raise ValueError("boom")

    with pytest.raises(ValueError):
        middleware(view)(make())

    assert remaining() is None


@db
def test_a_module_view_whose_select_is_due_after_the_deadline_answers_503(clock):
    from building_blocks.api import PublicAPIView

    class Slow(PublicAPIView):
        public_reason = "A test view."

        def get(self, request):
            clock.advance(DEADLINE_SECONDS)
            run_sql("SELECT 1")
            return self.ok({})

    assert stopped(middleware(Slow.as_view())(make()))


# The whole middleware stack: every middleware above this one handles its 503.


def slow_view(request):
    request_deadline.time.advance(DEADLINE_SECONDS)
    run_sql("SELECT 1")
    return HttpResponse("finished")


urlpatterns = [path("api/v1/dashboard/task/list/", slow_view)]


@db
def test_through_the_whole_stack_the_503_carries_cors_and_the_request_id(clock):
    with override_settings(REQUEST_DEADLINES=True, ROOT_URLCONF=__name__):
        response = Client().get("/api/v1/dashboard/task/list/", HTTP_ORIGIN="https://app.mulearn.org")

    assert stopped(response)
    assert response["Access-Control-Allow-Origin"] in ("*", "https://app.mulearn.org")
    assert body(response)["requestId"] == response["X-Request-Id"]
