"""The per-request deadline (issue 0033, ADR-006): 9 s, or 29 s on the long admin paths.

nginx stops waiting for gunicorn after 10 s, or 30 s on the paths in ADMIN_PATHS
(deploy/nginx/mulearn.conf lists the same paths in a map; tests/test_serving_config.py keeps the
two lists and every timeout aligned). The app stops a request a second earlier where stopping it
is safe, so a request whose answer nobody will receive doesn't keep holding a thread and the
database.

The deadline counts from when nginx passed the request on to gunicorn, once it had read the
request's body: the moment nginx's own read limit starts. nginx sends that time in
X-Request-Start, so the time a request waits for a free gunicorn thread counts too, however long
that is. nginx and the app must share a clock (the same host, or NTP).

What is stopped, and what never is:
- **A request whose time ran out before it started is refused, whatever its method.** It waited
  for a gunicorn thread until nginx gave up on it, and nothing has happened yet, so the client's
  retry can't overlap it.
- **A GET or HEAD request that hasn't changed anything is stopped at the deadline.** Each SELECT
  it sends to MySQL carries the time left as a MAX_EXECUTION_TIME hint, and MySQL stops the
  SELECT there (error 3024). A SELECT due after the deadline isn't sent.
- **Once a request changes something, it runs to the end.** Stopping it between two changes would
  leave half its work behind. A change is any SQL statement other than SELECT, SHOW, SET, EXPLAIN,
  DESCRIBE and the savepoint statements, any building_blocks.http call other than GET, HEAD and
  OPTIONS, external_json_request's POST, and any other outbound call marked with
  changed_something().
- **A read that fills a shared cache runs to the end too** (run_to_end()). Stopped at 9 s every
  time, a slow build would never fill its cache, and every request after it would be stopped as
  well; let it finish, and the next caller is fast. The leaderboard, the landing stats, the
  rankings and the other shared caches call it on a miss, before they build.
- **POST, PUT, PATCH and DELETE requests are never stopped once started.** Many of them call
  another service before their first write here: the auth server at sign-up, KKEM, Discord. They
  call it with `requests` directly, where no hook can see the call. Stopping them could leave this
  database and the other service out of step.
- **So a request that can't be stopped can outlive nginx.** nginx answers 504 at its limit while
  the write runs on, and a client that retries then may overlap it. The middleware logs every
  request that runs past its deadline: each is a write to make faster or to move into a Celery
  task.
- **The stop is RequestStopped, a BaseException.** So the `except Exception` blocks in legacy views
  can't catch it and carry on as if a row were missing. RequestDeadlineMiddleware is last in
  MIDDLEWARE: it turns the stop into a 503 with code platform.deadline_exceeded, and every other
  middleware handles that response.
- **Outbound HTTP calls are shortened only where that is safe.**
  - read_timeout() shortens a call that only reads, in a request that can be stopped.
    building_blocks.http applies it to GET, HEAD and OPTIONS.
  - pass_through_timeout() shortens a call whose answer goes straight back to the client, with
    nothing done after it, as in the auth proxies. It applies in any request that hasn't
    changed anything, whatever the method: nginx would answer 504 at the same moment, and either
    way the client can't tell whether the other service acted.
  - Other calls that may change something in the other service, such as external_json_request's
    POST, are never shortened. The other service may already have acted on one.
  - When a shortened call times out, raise_if_out_of_time() turns the view's own error for it into
    the stop, so the client gets the 503 it can retry, not an error that looks final.
- **Statements Django sends while it sets up a new database connection are never stopped.** A
  stop there would leave the connection half set up, and a persistent connection (issue 0046)
  would be reused that way.

Off until REQUEST_DEADLINES is on: SQL and timeouts are then left exactly as they were. It goes on
with the gunicorn and nginx cut-over (issues 0045 and 0047). A streaming response sends its body
after this middleware has returned, so the deadline doesn't cover it. Celery tasks have no request
deadline: their time limits are in building_blocks/tasks.py.
"""

import logging
import math
import re
import time
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.db import OperationalError, connections
from django.db.backends.signals import connection_created

from building_blocks.errors import DependencyUnavailable, error_code

logger = logging.getLogger(__name__)

# Seconds. nginx's proxy_read_timeout is one more on each (10 s and 30 s).
DEADLINE_SECONDS = 9
ADMIN_DEADLINE_SECONDS = 29

# Admin routes that may run past 9 s: imports, exports, CSV downloads, reports and bulk writes. Each
# is a regular expression matched against the start of the path, and deploy/nginx/mulearn.conf
# lists the same ones. Add a route only when it can't be made faster; a job that takes minutes
# belongs in a Celery task, not here.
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
    r"^/api/v1/public/(lc-report|lc-enrollment)/csv/",
)
_ADMIN_PATH = re.compile("|".join(f"(?:{pattern})" for pattern in ADMIN_PATHS))

# Requests that only read, so they can be stopped until they change something.
STOPPABLE_METHODS = frozenset({"GET", "HEAD"})

# MySQL's error for a statement stopped by MAX_EXECUTION_TIME (ER_QUERY_TIMEOUT).
QUERY_TIMEOUT = 3024
# A statement that reads only: the hint goes right after its first SELECT. On MySQL, Django writes
# a combined query as "(SELECT ...) UNION ALL (SELECT ...)", and a hint after the first SELECT
# holds the whole statement to it.
_SELECT = re.compile(r"^(\s*(?:\(\s*)*SELECT)\b", re.IGNORECASE)
# Statements that change nothing. Every other statement counts as a change, including ones this
# module doesn't know (CALL, WITH ... UPDATE): when in doubt, let the request finish.
_CHANGES_NOTHING = re.compile(
    r"^\s*(?:\(\s*)*(SELECT|SHOW|SET|EXPLAIN|DESCRIBE|DESC|SAVEPOINT|RELEASE\s+SAVEPOINT|ROLLBACK\s+TO)\b",
    re.IGNORECASE,
)


@error_code("platform.deadline_exceeded", "The request took too long")
class DeadlineExceeded(DependencyUnavailable):
    """What a stopped request answers. Raised by no one: RequestStopped is what stops a request."""

    public_message = "This request took too long and was stopped. Try again in a moment."


class RequestStopped(BaseException):
    """Stops a request at its deadline.

    A BaseException, like KeyboardInterrupt, so that `except Exception` doesn't catch it.
    """


@dataclass
class _Budget:
    ends_at: float  # on time.monotonic()'s clock
    stoppable: bool  # a GET or HEAD request
    changed: bool = False


# The budget object is shared, not copied, by contexts copied from the request's, so a change made
# in one of them (asgiref's sync_to_async copies the context) still counts.
_budget: ContextVar[_Budget | None] = ContextVar("request_deadline", default=None)


def deadline_for(path: str) -> int:
    """Seconds a request to ``path`` may run."""
    return ADMIN_DEADLINE_SECONDS if _ADMIN_PATH.match(path) else DEADLINE_SECONDS


def queued_seconds(request) -> float:
    """How long ago nginx passed ``request`` on, from X-Request-Start; 0 without a usable value.

    However long ago that was: gunicorn still runs a request it took from its queue long after nginx
    gave up on it, and such a request must be refused, a POST above all. A time in the future, or
    one that isn't a number, is ignored. nginx always sets the header, so a client can't send one
    of its own.
    """
    raw = request.META.get("HTTP_X_REQUEST_START", "")
    try:
        received = float(raw.removeprefix("t="))
    except ValueError:
        return 0.0
    queued = time.time() - received
    return queued if math.isfinite(queued) and queued >= 0 else 0.0


def remaining() -> float | None:
    """Seconds left before this request's deadline (negative once past), or None outside a request."""
    budget = _budget.get()
    return None if budget is None else budget.ends_at - time.monotonic()


def time_to_stop() -> float | None:
    """Seconds until this request is stopped (negative once due), or None if it can't be stopped."""
    budget = _budget.get()
    if budget is None or not budget.stoppable or budget.changed:
        return None
    return budget.ends_at - time.monotonic()


def changed_something() -> None:
    """Record that this request has changed something: from now on it runs to the end.

    Call it before an outbound call that may change something in another service and that
    building_blocks.http doesn't make, such as a POST with `requests` from a GET view.
    """
    budget = _budget.get()
    if budget is not None:
        budget.changed = True


def run_to_end() -> None:
    """Let this request run to the end, as a change does: it is about to fill a shared cache.

    Call it on a cache miss, before the build. Stopped at the deadline, a slow build would never be
    cached, and every later request would build and be stopped too; finished, it serves the next
    callers. nginx still answers 504 at its limit.
    """
    changed_something()


def raise_if_out_of_time(*, pass_through: bool = False) -> None:
    """Raise RequestStopped if this request's time is up and it can still be stopped.

    Call it where a call made with read_timeout(), or pass_through_timeout() with
    ``pass_through=True``, failed: when the shortened timeout is what ran out, the client gets the
    deadline's 503, not the view's own error for the failed call.
    """
    budget = _budget.get()
    if budget is None or budget.changed or not (budget.stoppable or pass_through):
        return
    if budget.ends_at - time.monotonic() <= 0:
        raise RequestStopped()


def _shortened(timeout, left: float):
    if left <= 0:
        raise RequestStopped()
    if timeout is None:
        return left
    if isinstance(timeout, int | float):
        return min(timeout, left)
    connect, read = timeout
    return (min(connect, left), min(read, left))


def read_timeout(timeout):
    """``timeout`` for an outbound call that only reads.

    In a request that can be stopped, no longer than the time left; with none left, the request is
    stopped instead of making the call. Anywhere else ``timeout`` comes back unchanged. requests
    applies a timeout to each socket read, so a reply that trickles in can still take longer.
    """
    left = time_to_stop()
    return timeout if left is None else _shortened(timeout, left)


def pass_through_timeout(timeout):
    """``timeout`` for a call whose answer goes straight back to the client, with nothing done after it.

    In any request that hasn't changed anything, no longer than the time left, because nginx drops
    a later answer anyway. With none left, the request is stopped and the call isn't made. Anywhere
    else ``timeout`` comes back unchanged.
    """
    budget = _budget.get()
    if budget is None or budget.changed:
        return timeout
    return _shortened(timeout, budget.ends_at - time.monotonic())


def with_execution_time(sql: str, milliseconds: int) -> str:
    """``sql`` with a MAX_EXECUTION_TIME hint, if it's a SELECT without a hint of its own."""
    if "/*+" in sql:
        return sql
    return _SELECT.sub(rf"\1 /*+ MAX_EXECUTION_TIME({milliseconds}) */", sql, count=1)


# The DB-API connection each database connection had when Django finished setting it up.
_SET_UP = "_request_deadline_set_up"


def _note_set_up(sender, connection, **kwargs):
    setattr(connection, _SET_UP, connection.connection)


# Django sends connection_created after it has set up a new connection.
connection_created.connect(_note_set_up, dispatch_uid="building_blocks.request_deadline")


def _is_set_up(connection) -> bool:
    """Whether Django has finished setting up ``connection``'s current database connection."""
    return connection.connection is not None and getattr(connection, _SET_UP, None) is connection.connection


class DeadlineWrapper:
    """A connection.execute_wrapper: notes changes, and holds a stoppable request's SELECTs to its deadline."""

    def __init__(self, vendor: str):
        self.vendor = vendor

    def __call__(self, execute, sql, params, many, context):
        budget = _budget.get()
        if budget is None:
            return execute(sql, params, many, context)
        if many or not isinstance(sql, str) or not _CHANGES_NOTHING.match(sql):
            # Noted before it runs: even a failed write may have done part of its work.
            budget.changed = True
            return execute(sql, params, many, context)
        left = time_to_stop()
        if left is None or not _SELECT.match(sql) or not _is_set_up(context["connection"]):
            # The last: Django's queries while it sets up a connection (connect(), with the server's
            # version and settings) are never stopped, so a connection is never left half set up.
            return execute(sql, params, many, context)
        if left <= 0:
            raise RequestStopped()
        sent = with_execution_time(sql, max(1, int(left * 1000))) if self.vendor == "mysql" else sql
        try:
            return execute(sent, params, many, context)
        except OperationalError as error:
            # Only a stop this module asked for: a SELECT with a hint of its own keeps its error.
            if sent is not sql and error.args and error.args[0] == QUERY_TIMEOUT:
                raise RequestStopped() from error
            raise


def _stopped_response():
    # Imported here: building_blocks.http imports this module, and settings.py imports
    # building_blocks.http before Django is set up, when DRF can't be imported yet.
    from building_blocks.api.exceptions import json_envelope

    response = json_envelope(
        http_status=DeadlineExceeded.http_status,
        code=DeadlineExceeded.code,
        general=[DeadlineExceeded.public_message],
    )
    response["Cache-Control"] = "no-store"
    return response


class RequestDeadlineMiddleware:
    """Last in MIDDLEWARE, so every other middleware handles the 503 it returns, CORS headers included."""

    def __init__(self, get_response):
        if not getattr(settings, "REQUEST_DEADLINES", False):
            raise MiddlewareNotUsed("REQUEST_DEADLINES is off.")
        self.get_response = get_response

    def __call__(self, request):
        seconds = deadline_for(request.path)
        queued = queued_seconds(request)
        budget = _Budget(
            ends_at=time.monotonic() + seconds - queued,
            stoppable=request.method in STOPPABLE_METHODS,
        )
        if budget.ends_at <= time.monotonic():
            # Nothing has happened yet, so refusing is safe for any method, and nginx has stopped
            # waiting: running it now would only overlap the client's retry.
            logger.warning(
                "Refused %s %s: it waited %.1f s for a thread, past its %s s deadline",
                request.method,
                request.path,
                queued,
                seconds,
            )
            return _stopped_response()
        token = _budget.set(budget)
        try:
            with ExitStack() as stack:
                for connection in connections.all():
                    stack.enter_context(connection.execute_wrapper(DeadlineWrapper(connection.vendor)))
                response = self.get_response(request)
        except RequestStopped:
            logger.warning("Stopped %s %s at its %s s deadline", request.method, request.path, seconds)
            return _stopped_response()
        finally:
            _budget.reset(token)
        overrun = time.monotonic() - budget.ends_at
        if overrun > 0:
            # A request that couldn't be stopped: nginx answered 504 while it ran on.
            logger.warning(
                "%s %s ran %.1f s past its %s s deadline%s",
                request.method,
                request.path,
                overrun,
                seconds,
                " after changing something" if budget.changed else "",
            )
        return response
