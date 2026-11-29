import logging

import pytest
from celery.signals import task_postrun, task_prerun
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory

from building_blocks import config
from building_blocks.config import ConfigError
from building_blocks.observability import context
from building_blocks.observability.middleware import RequestContextMiddleware
from building_blocks.observability.slow_queries import (
    LOGGER_NAME,
    SQL_PREVIEW_CHARS,
    SlowQueryLogger,
    SlowQueryMiddleware,
    log_slow_queries,
)

# No outer transaction; nothing to flush: building_blocks has no tables.
db = pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])

# Counts to a large number inside SQLite: slow enough to cross a 1 ms threshold.
SLOW_SQL = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < %s) SELECT count(*) FROM c WHERE %s <> ''"
)
COUNT_TO = 300_017
SECRET = "priya@example.com"


def slow_query():
    with connection.cursor() as cursor:
        cursor.execute(SLOW_SQL, [COUNT_TO, SECRET])
        return cursor.fetchone()[0]


def fast_query():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")


def slow_records(caplog):
    return [record for record in caplog.records if record.name == LOGGER_NAME]


def everything_logged(record):
    return record.getMessage() + repr(vars(record))


@pytest.fixture
def caplog_warning(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    return caplog


@db
def test_a_slow_statement_is_logged_with_the_request_id_and_without_its_parameters(caplog_warning):
    token = context.request_id.set("req_slowtest")
    try:
        with log_slow_queries(threshold_ms=1):
            assert slow_query() == COUNT_TO
    finally:
        context.request_id.reset(token)

    [record] = slow_records(caplog_warning)
    assert record.levelno == logging.WARNING
    assert record.request_id == "req_slowtest"
    assert record.duration_ms >= 1
    assert record.sql == SLOW_SQL
    assert "req_slowtest" in record.getMessage()
    assert "WITH RECURSIVE" in record.getMessage()
    assert SECRET not in everything_logged(record)
    assert str(COUNT_TO) not in everything_logged(record)


@db
def test_a_fast_statement_is_not_logged(caplog_warning):
    with log_slow_queries(threshold_ms=10_000):
        fast_query()
        slow_query()

    assert slow_records(caplog_warning) == []


@db
def test_only_the_first_500_characters_of_the_sql_are_logged(caplog_warning):
    padding = "SELECT 1 AS " + "a" * 1000
    with log_slow_queries(threshold_ms=0):
        with connection.cursor() as cursor:
            cursor.execute(padding)

    [record] = slow_records(caplog_warning)
    assert SQL_PREVIEW_CHARS == 500
    assert record.sql == padding[:500]
    assert padding[:501] not in everything_logged(record)


@db
def test_a_statement_that_fails_is_still_timed_and_the_error_still_raised(caplog_warning):
    with log_slow_queries(threshold_ms=0):
        with pytest.raises(Exception, match="no such table"):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table")

    [record] = slow_records(caplog_warning)
    assert record.sql == "SELECT * FROM no_such_table"


def test_executemany_logs_the_sql_once_without_the_parameter_lists(caplog_warning):
    logger = SlowQueryLogger(threshold_ms=0)
    calls = []

    def execute(sql, params, many, ctx):
        calls.append((sql, params, many))
        return "result"

    rows = [(SECRET,), ("other@example.com",)]
    assert logger(execute, "INSERT INTO t VALUES (%s)", rows, True, {}) == "result"

    assert calls == [("INSERT INTO t VALUES (%s)", rows, True)]
    [record] = slow_records(caplog_warning)
    assert record.many is True
    assert SECRET not in everything_logged(record)


def test_the_wrapper_is_removed_after_the_block():
    before = list(connection.execute_wrappers)
    with log_slow_queries(threshold_ms=1):
        assert any(isinstance(wrapper, SlowQueryLogger) for wrapper in connection.execute_wrappers)
    assert connection.execute_wrappers == before


@db
def test_the_middleware_logs_slow_queries_of_a_request_with_its_request_id(caplog_warning, settings):
    settings.SLOW_QUERY_MS = 1
    seen = {}

    def view(request):
        slow_query()
        seen["request_id"] = request.request_id
        return HttpResponse("ok")

    chain = RequestContextMiddleware(SlowQueryMiddleware(view))
    response = chain(RequestFactory().get("/"))

    [record] = slow_records(caplog_warning)
    assert record.request_id == seen["request_id"] == response["X-Request-Id"]
    assert not any(isinstance(wrapper, SlowQueryLogger) for wrapper in connection.execute_wrappers)


@db
def test_the_middleware_reads_the_threshold_from_settings(caplog_warning, settings):
    settings.SLOW_QUERY_MS = 10_000

    def view(request):
        slow_query()
        return HttpResponse("ok")

    SlowQueryMiddleware(view)(RequestFactory().get("/"))

    assert slow_records(caplog_warning) == []


@db
def test_a_celery_task_logs_its_slow_queries_with_the_task_name(caplog_warning, settings):
    settings.SLOW_QUERY_MS = 1

    class Task:
        name = "mu_celery.example.task"

    task = Task()
    task_prerun.send(sender=task, task_id="task-1", task=task, args=(), kwargs={})
    try:
        slow_query()
    finally:
        task_postrun.send(sender=task, task_id="task-1", task=task, args=(), kwargs={}, retval=None, state="SUCCESS")

    [record] = slow_records(caplog_warning)
    assert record.task == "mu_celery.example.task"
    assert record.request_id is None
    assert not any(isinstance(wrapper, SlowQueryLogger) for wrapper in connection.execute_wrappers)


def test_task_postrun_without_prerun_is_harmless():
    task_postrun.send(sender=None, task_id="never-started", task=None, args=(), kwargs={}, retval=None, state="SUCCESS")


def test_slow_query_ms_is_declared_with_a_default_of_200_and_a_minimum_of_0():
    assert config.value("SLOW_QUERY_MS", source=lambda name: None) == 200
    assert config.value("SLOW_QUERY_MS", source=lambda name: "50") == 50
    with pytest.raises(ConfigError, match="at least 0"):
        config.value("SLOW_QUERY_MS", source=lambda name: "-1")
