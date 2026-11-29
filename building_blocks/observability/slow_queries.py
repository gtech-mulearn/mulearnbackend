"""Log every SQL statement slower than SLOW_QUERY_MS, with its request id (issue 0044, ADR-012).

SlowQueryMiddleware installs the wrapper for each request and the Celery task signals install it
for each task (connected in BuildingBlocksConfig.ready). A slow statement is logged at WARNING
with its duration and the first 500 characters of its SQL. Parameter values are never logged:
they can hold personal data. The SQL is Django's, with %s placeholders, so it holds none either,
unless raw SQL was written with values pasted in, which code must never do.

SLOW_QUERY_MS defaults to 200; 0 logs every statement, for a local investigation only.
"""

import logging
import time
from contextlib import ExitStack, contextmanager

from django.conf import settings
from django.db import connections

from building_blocks.observability import context

LOGGER_NAME = __name__
SQL_PREVIEW_CHARS = 500
DEFAULT_THRESHOLD_MS = 200

logger = logging.getLogger(LOGGER_NAME)


def threshold_ms() -> int:
    return getattr(settings, "SLOW_QUERY_MS", DEFAULT_THRESHOLD_MS)


class SlowQueryLogger:
    """A connection.execute_wrapper that times each statement and logs the slow ones."""

    def __init__(self, threshold_ms: int, task: str | None = None):
        self.threshold_ms = threshold_ms
        self.task = task

    def __call__(self, execute, sql, params, many, ctx):
        start = time.perf_counter()
        try:
            return execute(sql, params, many, ctx)
        finally:
            duration_ms = (time.perf_counter() - start) * 1000
            if duration_ms >= self.threshold_ms:
                self._log(duration_ms, sql, many)

    def _log(self, duration_ms: float, sql, many: bool) -> None:
        preview = str(sql)[:SQL_PREVIEW_CHARS]
        request_id = context.current_request_id()
        extra = {"duration_ms": round(duration_ms, 1), "sql": preview, "many": many, "request_id": request_id}
        if self.task is not None:
            extra["task"] = self.task
        logger.warning(
            "Slow query: %.1f ms (request %s%s): %s",
            duration_ms,
            request_id,
            f", task {self.task}" if self.task else "",
            preview,
            extra=extra,
        )


@contextmanager
def log_slow_queries(threshold_ms: int, task: str | None = None):
    """Log statements slower than ``threshold_ms`` on every database connection inside the block."""
    wrapper = SlowQueryLogger(threshold_ms, task=task)
    with ExitStack() as stack:
        for connection in connections.all():
            stack.enter_context(connection.execute_wrapper(wrapper))
        yield wrapper


class SlowQueryMiddleware:
    """Right after RequestContextMiddleware, so the request id is set for every statement."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with log_slow_queries(threshold_ms()):
            return self.get_response(request)


# Celery: one wrapper per running task, installed on task_prerun and removed on task_postrun.
# Both signals run on the task's own thread.
_running_tasks: dict[str, ExitStack] = {}


def _task_started(task_id=None, task=None, **kwargs) -> None:
    stack = ExitStack()
    stack.enter_context(log_slow_queries(threshold_ms(), task=getattr(task, "name", None)))
    _running_tasks[task_id] = stack


def _task_finished(task_id=None, **kwargs) -> None:
    stack = _running_tasks.pop(task_id, None)
    if stack is not None:
        stack.close()


def connect_celery_signals() -> None:
    from celery.signals import task_postrun, task_prerun

    task_prerun.connect(_task_started, dispatch_uid="building_blocks.slow_queries.prerun")
    task_postrun.connect(_task_finished, dispatch_uid="building_blocks.slow_queries.postrun")
