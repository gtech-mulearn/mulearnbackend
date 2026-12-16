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
  SELECT there (error 3024). A SELECT due after the deadline isn't sent, and neither is a first
  change: nothing has happened yet, and nginx has stopped waiting.
- **Once a request changes something, it runs to the end.** Stopping it between two changes would
  leave half its work behind. A change is any SQL statement other than SELECT, SHOW, SET, EXPLAIN,
  DESCRIBE and the savepoint statements, any building_blocks.http call other than GET, HEAD and
  OPTIONS, external_json_request's POST, a task sent with safe_enqueue or send_on_commit, and any
  other outbound call marked with changed_something().
- **The request filling a shared cache gets up to a minute for the build** (filling()). Stopped at
  9 s every time, a slow build would never be stored, and every request after it would be stopped
  as well. One request at a time, across every server, claims the fill in the cache the build is
  stored in, and its SELECTs then carry the minute's limit instead of the request's; the others
  that miss meanwhile build as before and are stopped, so a burst of misses can't hold every
  thread. With that cache down nobody claims: nothing could be stored. Once the build is stored,
  the request can be stopped again.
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
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.db import OperationalError, connections
from django.db.backends.signals import connection_created

from building_blocks.cache import claim, let_go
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
    filling: int = 0  # shared caches this request is filling right now
    fill_ends_at: float = 0.0  # while filling: when the fill is stopped, on time.monotonic()'s clock
    filled: bool = False  # it has filled one: for the overrun log


def _stops_at(budget: _Budget, *, pass_through: bool = False) -> float | None:
    """When this request is stopped, on time.monotonic()'s clock, or None if it can't be.

    A request that changed something runs to the end. One filling a shared cache is stopped when
    its fill's time is up. Otherwise a GET or HEAD is stopped at its deadline, and so is any
    request when ``pass_through`` (an answer nginx would drop anyway).
    """
    if budget.changed:
        return None
    if budget.filling:
        return budget.fill_ends_at
    return budget.ends_at if budget.stoppable or pass_through else None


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
    stops_at = None if budget is None else _stops_at(budget)
    return None if stops_at is None else stops_at - time.monotonic()


def _note_change(budget: _Budget, *, may_stop: bool = True) -> None:
    # A request that can still be stopped and whose time is up is stopped before its first change,
    # while nothing has happened: nginx has stopped waiting for it.
    if may_stop:
        stops_at = _stops_at(budget)
        if stops_at is not None and stops_at <= time.monotonic():
            raise RequestStopped()
    budget.changed = True


def changed_something() -> None:
    """Record that this request is about to change something: from now on it runs to the end.

    Call it before an outbound call that may change something in another service and that
    building_blocks.http doesn't make, such as a POST with `requests` from a GET view. A GET or
    HEAD request whose time is already up is stopped here instead, before the call.
    """
    budget = _budget.get()
    if budget is not None:
        _note_change(budget)


# Seconds a claimed fill may take from its claim; then it is stopped like any other request.
FILL_SECONDS = 60
# How long a claim lasts if the request holding it never lets go (it crashed, or the cache didn't
# answer). Longer than a fill's SQL may take. Python work between statements isn't held to
# FILL_SECONDS, so a request may still be building when its claim lapses: another can then claim and
# build too, which costs a second build and nothing else. A request lets go only of its own claim.
FILL_CLAIM_SECONDS = 90
_FILL_KEY = "deadline-fill:"


def _claims():
    """Where fills are claimed: the default cache, which the fills are stored in.

    So a request claims only when it could store what it builds. With that Redis down, cache.add()
    returns nothing (IGNORE_EXCEPTIONS, building_blocks/cache.py) and nobody claims, even while the
    state Redis is up. An evicted claim only lets a second request fill at the same time.
    """
    # Imported here: settings.py imports this module before Django is set up.
    from django.core.cache import caches

    return caches["default"]


def _claim_fill(name: str) -> str | None:
    """This request's claim on the fill of ``name`` (its token), or None if it has none."""
    try:
        return claim(_claims(), _FILL_KEY + name, FILL_CLAIM_SECONDS)
    except Exception:
        # The deployed cache answers a down Redis with a refused claim (IGNORE_EXCEPTIONS); this is
        # for a cache that raises instead. Nothing could be stored in it either.
        return None


def _release_fill(name: str, token: str) -> None:
    try:
        let_go(_claims(), _FILL_KEY + name, token)
    except Exception as error:
        logger.warning(
            "Couldn't let go of the claim to fill %s (%s); it lapses after %s s",
            name,
            type(error).__name__,
            FILL_CLAIM_SECONDS,
        )


@contextmanager
def filling(name: str):
    """Build and store the shared cache ``name`` in this block, with up to FILL_SECONDS for it if this
    request is the one filling it.

    Use it on a miss, around both the build and the cache.set, for a cache every caller shares.
    One request at a time, across every server, claims ``name``; until the end of the block it is
    stopped FILL_SECONDS after its claim instead of at its deadline, and its SELECTs carry that limit.
    nginx still answers 504 at its own limit. Every other request that misses meanwhile builds as
    before and can be stopped. No request claims while the cache is down (_claims()). After the
    block the request can be stopped at its deadline again, unless it changed something. A request
    that can't be stopped, or is already filling, claims nothing. One whose time is up is stopped
    here, before the build.

    Yields whether this request claimed the fill.
    """
    budget = _budget.get()
    left = time_to_stop()
    if left is None or budget.filling:
        # A fill inside a fill keeps the outer one's claim and limit.
        yield False
        return
    if left <= 0:
        raise RequestStopped()
    claimed_at = time.monotonic()
    token = _claim_fill(name)
    if token is None:
        yield False
        return
    budget.filling += 1
    budget.fill_ends_at = claimed_at + FILL_SECONDS
    budget.filled = True
    try:
        yield True
    finally:
        budget.filling -= 1
        _release_fill(name, token)


def raise_if_out_of_time(*, pass_through: bool = False) -> None:
    """Raise RequestStopped if this request's time is up and it can still be stopped.

    Call it where a call made with read_timeout(), or pass_through_timeout() with
    ``pass_through=True``, failed: when the shortened timeout is what ran out, the client gets the
    deadline's 503, not the view's own error for the failed call.
    """
    budget = _budget.get()
    stops_at = None if budget is None else _stops_at(budget, pass_through=pass_through)
    if stops_at is not None and stops_at <= time.monotonic():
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
    stops_at = None if budget is None else _stops_at(budget, pass_through=True)
    return timeout if stops_at is None else _shortened(timeout, stops_at - time.monotonic())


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
            # Noted before it runs: even a failed write may have done part of its work. A first
            # change due after the deadline is stopped instead, but never while Django sets up a
            # connection.
            _note_change(budget, may_stop=_is_set_up(context["connection"]))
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
            # The route, not the path: a path can name a person or hold a token.
            route = getattr(getattr(request, "resolver_match", None), "route", None) or "an unresolved path"
            logger.warning("Stopped %s %s at its %s s deadline", request.method, route, seconds)
            return _stopped_response()
        finally:
            _budget.reset(token)
        overrun = time.monotonic() - budget.ends_at
        if overrun > 0:
            # A request that couldn't be stopped: nginx answered 504 while it ran on.
            if budget.changed:
                cause = " after changing something"
            elif budget.filled:
                cause = " after filling a shared cache"
            else:
                cause = ""
            logger.warning(
                "%s %s ran %.1f s past its %s s deadline%s", request.method, request.path, overrun, seconds, cause
            )
        return response
