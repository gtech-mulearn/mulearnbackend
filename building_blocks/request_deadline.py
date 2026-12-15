"""The per-request deadline (issue 0033, ADR-006): 9 s, or 29 s on the long admin paths.

nginx stops waiting for gunicorn after 10 s, or 30 s on the paths in ADMIN_PATHS
(deploy/nginx/mulearn.conf lists the same paths in a map; tests/test_serving_config.py keeps the
two lists and every timeout aligned). The app gives up a second earlier, so a request doesn't
run on after nginx has answered 504 and the client may have retried.

- RequestDeadlineMiddleware sets the deadline when the request reaches Django.
- For the rest of the request, each SELECT sent to MySQL carries what is left of the deadline
  as a MAX_EXECUTION_TIME optimizer hint, and MySQL stops it there (error 3024). A SELECT that
  would start after the deadline isn't sent. Both raise RequestDeadlineExceeded: a 503 with
  code platform.deadline_exceeded from module and DRF views.
- Writes are never cut short. Stopping an INSERT or UPDATE part way through a request that
  isn't in a transaction would leave half its work behind.

Off until REQUEST_DEADLINES is on. It goes on with the gunicorn and nginx cut-over
(issues 0045 and 0047), so the servers that run without nginx are unchanged until then.
Celery tasks have no request deadline: their time limits are in building_blocks/tasks.py.
"""

import re
import time
from contextlib import ExitStack
from contextvars import ContextVar

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.db import OperationalError, connections

from building_blocks.errors import DependencyUnavailable, error_code

# Seconds. nginx's proxy_read_timeout is one more on each (10 s and 30 s).
DEADLINE_SECONDS = 9
ADMIN_DEADLINE_SECONDS = 29

# Admin routes that may run past 9 s: imports, exports, CSV downloads, reports and bulk writes. Each is a
# regular expression matched against the start of the path, and deploy/nginx/mulearn.conf
# lists the same ones. Add a route only when it can't be made faster; a job that takes
# minutes belongs in a Celery task, not here.
ADMIN_PATHS = (
    r"^/api/v1/dashboard/karma-voucher/(import|export)/",
    r"^/api/v1/dashboard/organisation/import/",
    r"^/api/v1/dashboard/organisation/institutes/[^/]+/csv/",
    r"^/api/v1/dashboard/task/(import|csv)/",
    r"^/api/v1/dashboard/user/(csv|verification/csv)/",
    r"^/api/v1/dashboard/roles/(bulk-assign|bulk-assign-excel|csv)/",
    r"^/api/v1/dashboard/ig/csv/",
    r"^/api/v1/dashboard/(zonal|district|campus)/(student|college)-details/csv/",
    r"^/api/v1/dashboard/career-lab/hiring/csv/",
    r"^/api/v1/dashboard/achievement/bulk-(issue|claim)/",
    r"^/api/v1/dashboard/media-content/bulk/",
    r"^/api/v1/dashboard/manage-interns/interns/(import|export)/",
    r"^/api/v1/dashboard/manage-interns/reviews/(monthly|timesheets)/missing/export/",
    r"^/api/v1/dashboard/learningcircle/meeting/report/export/",
    r"^/api/v1/dashboard/company/impact-report/",
    r"^/api/v1/dashboard/enabler/reports/",
)
_ADMIN_PATH = re.compile("|".join(f"(?:{pattern})" for pattern in ADMIN_PATHS))

# MySQL's error for a statement stopped by MAX_EXECUTION_TIME (ER_QUERY_TIMEOUT).
QUERY_TIMEOUT = 3024
# A statement that reads only: the hint goes right after its first keyword.
_SELECT = re.compile(r"^(\s*SELECT)\b", re.IGNORECASE)

_deadline: ContextVar[float | None] = ContextVar("request_deadline", default=None)


@error_code("platform.deadline_exceeded", "The request took too long")
class RequestDeadlineExceeded(DependencyUnavailable):
    public_message = "This request took too long and was stopped. Try again in a moment."


def deadline_for(path: str) -> int:
    """Seconds a request to ``path`` may run."""
    return ADMIN_DEADLINE_SECONDS if _ADMIN_PATH.match(path) else DEADLINE_SECONDS


def remaining() -> float | None:
    """Seconds left before this request's deadline (negative once past), or None outside a request."""
    deadline = _deadline.get()
    return None if deadline is None else deadline - time.monotonic()


def with_execution_time(sql: str, milliseconds: int) -> str:
    """``sql`` with a MAX_EXECUTION_TIME hint, if it's a SELECT without a hint of its own."""
    if "/*+" in sql:
        return sql
    return _SELECT.sub(rf"\1 /*+ MAX_EXECUTION_TIME({milliseconds}) */", sql, count=1)


class DeadlineWrapper:
    """A connection.execute_wrapper that holds each SELECT to the time left in the request."""

    def __init__(self, vendor: str):
        self.vendor = vendor

    def __call__(self, execute, sql, params, many, context):
        left = remaining()
        if left is None or many or not isinstance(sql, str) or not _SELECT.match(sql):
            return execute(sql, params, many, context)
        if left <= 0:
            raise RequestDeadlineExceeded()
        if self.vendor == "mysql":
            sql = with_execution_time(sql, max(1, int(left * 1000)))
        try:
            return execute(sql, params, many, context)
        except OperationalError as error:
            if error.args and error.args[0] == QUERY_TIMEOUT:
                raise RequestDeadlineExceeded() from error
            raise


class RequestDeadlineMiddleware:
    """Early in MIDDLEWARE, so the deadline counts from when Django receives the request."""

    def __init__(self, get_response):
        if not getattr(settings, "REQUEST_DEADLINES", False):
            raise MiddlewareNotUsed("REQUEST_DEADLINES is off.")
        self.get_response = get_response

    def __call__(self, request):
        token = _deadline.set(time.monotonic() + deadline_for(request.path))
        try:
            with ExitStack() as stack:
                for connection in connections.all():
                    stack.enter_context(connection.execute_wrapper(DeadlineWrapper(connection.vendor)))
                return self.get_response(request)
        finally:
            _deadline.reset(token)
