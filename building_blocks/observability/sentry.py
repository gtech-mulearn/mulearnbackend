"""Error reports to Sentry (issue 0043, docs/architecture/11-reliability-and-observability.md).

``setup()`` does nothing unless SENTRY_DSN is set. Then, once per process, it starts the Sentry SDK
with its default integrations (Django, Celery and logging among them, but not Redis), for the
environment MULEARN_ENV and the build RELEASE. An uncaught exception becomes an event, and so does a
log record at ERROR or above: most views here catch their errors and log them, and sentry-sdk 3 no
longer sends those by default. Records from INFO up become breadcrumbs on the next event. No record
is sent as a Sentry log: sentry-sdk 3 sends every INFO record that way by default, unscrubbed, and
``before_send_log`` drops any that would still be sent. OpenTelemetry's own records (a collector
that can't be reached) are neither events nor breadcrumbs: they would be one event per export.

Tracing stays with OpenTelemetry (otel.py). Sentry samples no span: ``traces_sampler`` answers 0 even
for a request whose ``sentry-trace`` header says "sampled" (with no sampler, sentry-sdk 3 follows the
header and sends the request's spans, raw URL and all). sentry-sdk 3 can't drop a span in
``before_send_span``, only change it, so any span that would still be sent loses its name and
attributes there. A request's own ``sentry-trace`` and ``baggage`` headers are removed
before Sentry reads them (``wsgi_without_sentry_trace``, ``asgi_without_sentry_trace``), so a
caller can't put values in what the error reports carry. Sentry adds no trace headers to the HTTP
calls this backend makes; its Celery integration still puts them in each task message, which stays
inside the broker.

Nothing personal leaves the process:

- ``data_collection`` turns off what the integrations would attach: the user, cookies, headers,
  request bodies, query strings, database parameters, task arguments and local variables;
- ``before_send`` keeps only the request's method, drops the user, names an error on a path no
  route matched "unresolved" rather than by its path, and scrubs every string left (an exception's
  message, a log message and its arguments, extra values, tags) by the rules telemetry follows
  (``scrub`` in building_blocks/observability/logging.py): emails, muids, phone numbers, tokens, IP
  addresses, a value a MySQL error quotes and sensitive ``key=value`` pairs are replaced, and a
  mapping key that names a sensitive value loses its value;
  The fields that name the build and its packages (``RELEASE_FIELDS``) are kept as they are: a
  four-part version would read as an IP address;
- ``before_breadcrumb`` does the same to each breadcrumb (a log line, a query, an outgoing call).
  An outgoing call's keeps only its method, its status and the scheme and host of its URL
  (``url.full`` in sentry-sdk 3): a path can hold a secret (a Discord webhook's or a bot's token) or
  a person's id;
- a request's repr (``<WSGIRequest: GET '/path?query'>``, which Django's security loggers pass as
  extra data, or DRF's) is replaced wherever it appears;
- the Redis integration is off: its breadcrumbs name each key, and a rate-limit key holds the
  caller's IP address (OpenTelemetry traces Redis commands without their arguments);
- the error middleware's request dump (REQUEST_DUMP_LOGGER: path, auth claims and body) is neither an
  event nor a breadcrumb. The exception it describes is reported by the Django integration;
- neither are the request lines of channels' runserver (daphne, ``SERVER_LOGGERS``), which logs every
  500 at ERROR with the request's raw path and query. Sentry's Django integration already ignores
  Django's own (django.server, django.request);
- the servers' own lines (``SERVER_OWN_LOGGERS``) are no breadcrumbs: gunicorn's access log names
  every request, and daphne's warning that an application "took too long to shut down" its path.
  Their errors are still events: daphne's "Exception inside application" is how a WebSocket
  consumer's crash is reported. gunicorn's name the request ("Error handling request %s %s", its
  method and URI), so one keeps its message's template, not the values put in it. A line logged
  already formatted (daphne logs some tracebacks that way) is scrubbed as any string is. gunicorn's
  master doesn't load the application, so its own lines (WORKER TIMEOUT) never reach Sentry.
"""

import logging
import re
import threading
from collections.abc import Mapping
from fnmatch import fnmatchcase
from urllib.parse import urlsplit

import sentry_sdk
from django.conf import settings
from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger, ignore_logger_for_events
from sentry_sdk.integrations.redis import RedisIntegration

from building_blocks.observability.logging import REDACTED, REQUEST_DUMP_LOGGER, is_sensitive, scrub

logger = logging.getLogger(__name__)

# What the integrations may collect: nothing about a person or a request's content.
DATA_COLLECTION = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}

# The transaction name of an error on a path no route matched.
UNRESOLVED = "unresolved"
# OpenTelemetry's own loggers, as a pattern sentry-sdk matches with fnmatch.
OTEL_LOGGERS = "opentelemetry.*"
# channels' runserver (daphne): its request lines carry a request's raw path and query, and the 500
# it logs at ERROR is reported by the Django integration already. Neither an event nor a breadcrumb.
SERVER_LOGGERS = ("django.channels.server",)
# The servers' own loggers, gunicorn's access log among them: no line is a breadcrumb. gunicorn's
# errors keep their message's template only (the module docstring says why). As fnmatch patterns.
SERVER_OWN_LOGGERS = ("gunicorn", "gunicorn.*", "daphne", "daphne.*")
GUNICORN_LOGGERS = ("gunicorn", "gunicorn.*")
# What a request's repr becomes, wherever it appears.
REQUEST = "<request>"
_REQUEST_REPR = re.compile(r"<(?:WSGI|ASGI|Http|rest_framework\.request\.)Request: [^>]*>")
# What an outgoing call's breadcrumb keeps, besides its URL, and the keys its URL is under.
HTTP_CRUMB_KEYS = frozenset(
    {"method", "http.method", "http.request.method", "status_code", "http.response.status_code", "reason"}
)
HTTP_CRUMB_URL_KEYS = frozenset({"url", "url.full"})
# An event's fields that name the build and its packages: nothing personal, and not scrubbed.
RELEASE_FIELDS = frozenset({"release", "dist", "environment", "modules", "sdk", "platform"})
# What a span sentry-sdk 3 would still send becomes (it can't be dropped).
EMPTY_SPAN = {"name": "span", "attributes": {}}
# A request's headers Sentry would continue a caller's trace from, as WSGI and ASGI spell them.
SENTRY_TRACE_HEADERS = ("sentry-trace", "baggage")
_WSGI_KEYS = tuple("HTTP_" + name.upper().replace("-", "_") for name in SENTRY_TRACE_HEADERS)
_ASGI_NAMES = tuple(name.encode() for name in SENTRY_TRACE_HEADERS)

_lock = threading.Lock()
_set_up = False


def setup(*, transport=None) -> bool:
    """Start the Sentry SDK in this process when SENTRY_DSN is set; True if it did.

    Call it before the WSGI or ASGI application is made, as Sentry's Django integration asks. A
    second call does nothing. ``transport`` replaces the HTTP one (tests).
    """
    global _set_up
    dsn = settings.SENTRY_DSN
    if not dsn:
        return False
    with _lock:
        if _set_up:
            return False
        sentry_sdk.init(
            dsn=dsn,
            environment=settings.MULEARN_ENV,
            release=settings.RELEASE or None,
            data_collection=DATA_COLLECTION,
            max_request_body_size="never",
            traces_sample_rate=None,
            traces_sampler=never_sample,
            before_send_span=before_send_span,
            trace_propagation_targets=[],
            integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
            disabled_integrations=[RedisIntegration()],
            before_send=before_send,
            before_breadcrumb=before_breadcrumb,
            before_send_log=before_send_log,
            transport=transport,
        )
        # Its lines repeat an uncaught exception, which the Django integration reports anyway, with
        # the request's body, which no scrub can clean. Neither an event, a breadcrumb nor a Sentry log.
        ignore_logger_for_events(REQUEST_DUMP_LOGGER)
        ignore_logger(REQUEST_DUMP_LOGGER)
        # A collector that can't be reached logs an error per export batch: the JSON logs have them.
        ignore_logger_for_events(OTEL_LOGGERS)
        ignore_logger(OTEL_LOGGERS)
        # A request's raw path and query, which no scrub can clean. The JSON logs have them.
        for name in SERVER_LOGGERS:
            ignore_logger_for_events(name)
            ignore_logger(name)
        _set_up = True
    logger.info("Sentry error reporting is on")
    return True


def before_send(event, hint):
    """``event`` without the request's content, the user or personal data in any string."""
    request = event.get("request")
    if isinstance(request, Mapping):
        event["request"] = {"method": request.get("method")} if request.get("method") else {}
    event.pop("user", None)
    logentry = event.get("logentry")
    if _matches(event.get("logger"), GUNICORN_LOGGERS) and isinstance(logentry, Mapping):
        event["logentry"] = {"message": logentry.get("message")}
        event.pop("extra", None)
    # Django names an error's transaction by its route, or by its path when no route matched.
    info = event.get("transaction_info")
    if isinstance(info, Mapping) and info.get("source") == "url":
        event["transaction"] = UNRESOLVED
    return {key: value if key in RELEASE_FIELDS else scrubbed(value) for key, value in event.items()}


def never_sample(sampling_context):
    """0: Sentry samples no span, whatever a request's sentry-trace header says."""
    return 0.0


def before_send_span(span, hint):
    """A span without its name or attributes: sentry-sdk 3 sends a span whatever this returns, and
    never_sample means none should reach it (tracing is OpenTelemetry's)."""
    return dict(EMPTY_SPAN, attributes={})


def before_send_log(log, hint):
    """None: no record is sent as a Sentry log (the module docstring says why)."""
    return None


def before_breadcrumb(crumb, hint):
    """``crumb`` without personal data in any string, or None for a server's own line. An outgoing
    call's keeps only its method, its status and its URL's origin: not its path, query or fragment,
    under whichever key."""
    if _matches(crumb.get("category"), SERVER_OWN_LOGGERS):
        return None
    data = crumb.get("data")
    if crumb.get("type") == "http" and isinstance(data, Mapping):
        crumb["data"] = {
            key: _origin(value) if key in HTTP_CRUMB_URL_KEYS else value
            for key, value in data.items()
            if key in HTTP_CRUMB_KEYS or (key in HTTP_CRUMB_URL_KEYS and isinstance(value, str))
        }
    return scrubbed(crumb)


def _matches(logger_name, patterns) -> bool:
    return isinstance(logger_name, str) and any(fnmatchcase(logger_name, pattern) for pattern in patterns)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}" if parts.scheme and parts.hostname else REQUEST


def wsgi_without_sentry_trace(application):
    """``application`` called without the request's sentry-trace and baggage headers."""

    def call(environ, start_response):
        for key in _WSGI_KEYS:
            environ.pop(key, None)
        return application(environ, start_response)

    return call


def asgi_without_sentry_trace(application):
    """``application`` called without the request's sentry-trace and baggage headers."""

    async def call(scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            headers = [(name, value) for name, value in scope.get("headers", []) if name.lower() not in _ASGI_NAMES]
            scope = {**scope, "headers": headers}
        await application(scope, receive, send)

    return call


def scrubbed(value):
    """``value`` with every string scrubbed and every sensitive mapping key's value redacted.

    Anything else (a datetime, a number) is kept as it is, so the SDK can still serialise it.
    """
    if isinstance(value, str):
        return scrub(_REQUEST_REPR.sub(REQUEST, value))
    if isinstance(value, Mapping):
        return {key: REDACTED if is_sensitive(key) else scrubbed(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrubbed(item) for item in value]
    return value
