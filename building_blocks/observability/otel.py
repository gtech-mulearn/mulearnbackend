"""OpenTelemetry traces and metrics (issue 0043, ADR-012, docs/architecture/11-reliability-and-observability.md).

``setup(role)`` does nothing unless OTEL_ENABLED is true. Then, once per process, it:

- sends traces and metrics over OTLP/HTTP to the collector at OTEL_EXPORTER_OTLP_ENDPOINT
  (``http://localhost:4318`` when empty), as service ``mulearnbackend`` in namespace ``mulearn``,
  with the environment (MULEARN_ENV) and the role (web, worker, beat or relay) as resource
  attributes;
- traces Django requests (except health checks), MySQL statements, Redis commands and Celery
  tasks. Every request and task is recorded: a caller's ``traceparent`` header can name the trace,
  but can't turn its recording off (``RecordRequestsAndTasks``). A query or command made outside
  any request or task (the outbox relay's poll every second, a health check's ping) isn't: alone
  it would be a trace of one span, 86,000 a day from the relay alone;
- ends the span of a task the broker refused (``end_refused_sends``). The Celery instrumentation
  starts a send's span, and makes it current, when Celery is about to publish, and ends it only once
  the message is published: after a refusal the span would stay current, so the process's next query
  or send would join it, and its entry in the instrumentation's table would never be freed. Every
  send goes through ``Celery.send_task``, so that is where it is ended;
- stops within ``SHUTDOWN_SECONDS`` when the process exits, sending what it still holds: a
  collector that can't be reached doesn't hold up a stopping worker.

Nothing personal leaves the process. Every span goes through ``ScrubbingSpanExporter`` first:

- the request's concrete URL, path and query are dropped; the route it matched (``http.route``,
  such as ``api/v1/dashboard/profile/user-profile/<str:muid>/``) stays. A path names a person by
  muid, and some carry a token or an invite link's id, which no pattern below can tell apart;
- the caller's address, its user agent, and any request or response header an instrumentation
  was configured to record, are dropped, as are the signed-in user's id (``enduser.id``) and any
  attribute whose name says it is sensitive (a ``*.email`` or ``*.token``);
- the span, its parent and its links lose their ``tracestate``, which a caller's request can set to
  anything; a link's attributes are scrubbed as a span's are;
- every other string, the span's name, its status message and its events' attributes (an
  exception's message and stack) lose emails, muids, phone numbers, tokens and sensitive
  ``key=value`` pairs, by the rules the JSON logs follow (``scrub`` in
  building_blocks/observability/logging.py).

Without those rules the instrumentations already keep the rest out: a MySQL statement is recorded as
the driver's template, without its parameters, and a Redis command as its name and ``?`` for each
argument.

Metrics aren't scrubbed, so a request's metrics keep only what ``HTTP_METRIC_KEYS`` names: its
method, status, route, scheme, protocol and error type, never its path, host or caller. Two layers
do it: the stable HTTP conventions (OTEL_SEMCONV_STABILITY_OPT_IN=http, which ``setup`` sets),
whose request metrics carry no path, and a view that keeps only those keys on every ``http.server.*``
instrument, whatever the instrumentation records. Without them a request no view handled (a 404,
or one a middleware answered) would carry its raw path and query, and anyone could make a new time
series per address. Every other metric (the bot heartbeat's counters) keeps its own attributes.
"""

import atexit
import functools
import logging
import os
import threading
import time
from collections.abc import Sequence

from django.conf import settings
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import Decision, Sampler, SamplingResult
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, TraceState, get_current_span

from building_blocks.observability.logging import is_sensitive, scrub

logger = logging.getLogger(__name__)

SERVICE_NAME = "mulearnbackend"
DEFAULT_ENDPOINT = "http://localhost:4318"
ROLES = ("web", "worker", "beat", "relay")
SEMCONV_OPT_IN = "OTEL_SEMCONV_STABILITY_OPT_IN"
# Requests to these aren't traced: the balancer and the container runtime poll them every few seconds.
EXCLUDED_URLS = "/healthz/"
# How long a stopping process waits, in all, to send what it holds.
SHUTDOWN_SECONDS = 5.0
# The attributes a request's metrics keep (the module docstring says why), in the stable
# conventions and, should the old ones be reported, in theirs.
HTTP_METRIC_KEYS = frozenset(
    {
        "http.request.method",
        "http.response.status_code",
        "http.route",
        "url.scheme",
        "network.protocol.version",
        "error.type",
        "http.method",
        "http.status_code",
        "http.scheme",
        "http.flavor",
    }
)

# Dropped from every span: the concrete URL (http.route stays), the caller, its user agent and
# the signed-in user (logs carry the user id; a trace is matched to them by its trace id).
DROPPED_KEYS = frozenset(
    {
        "enduser.id",
        "http.url",
        "http.target",
        "url.full",
        "url.path",
        "url.query",
        "client.address",
        "client.port",
        "http.client_ip",
        "http.user_agent",
        "user_agent.original",
    }
)
DROPPED_PREFIXES = ("http.request.header.", "http.response.header.")
# Dropped from a server span, where the peer is the caller. Kept unscrubbed on any other span, where
# the peer is what this process called.
DROPPED_SERVER_KEYS = frozenset(
    {
        "net.peer.ip",
        "net.peer.port",
        "net.sock.peer.addr",
        "net.sock.peer.port",
        "net.peer.name",
        "network.peer.address",
        "network.peer.port",
    }
)

_lock = threading.Lock()
_set_up = False
_providers: list = []


def setup(role: str, *, span_exporter: SpanExporter | None = None, metric_reader: MetricReader | None = None) -> bool:
    """Turn tracing and metrics on for this process when OTEL_ENABLED is true; True if it did.

    Call it before the WSGI or ASGI application is made: the Django instrumentation adds its
    middleware to settings.MIDDLEWARE, which the application reads once. A second call does
    nothing. ``span_exporter`` and ``metric_reader`` replace the OTLP ones (tests).
    """
    global _set_up
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}: use one of {', '.join(ROLES)}.")
    if not settings.OTEL_ENABLED:
        return False
    with _lock:
        if _set_up:
            return False
        endpoint = (settings.OTEL_EXPORTER_OTLP_ENDPOINT or DEFAULT_ENDPOINT).rstrip("/")
        resource = Resource.create(
            {
                "service.name": SERVICE_NAME,
                "service.namespace": "mulearn",
                "deployment.environment": settings.MULEARN_ENV,
                "mulearn.role": role,
            }
        )
        # Each stops through shutdown(), with its deadline, not through its own exit handler.
        tracer_provider = TracerProvider(resource=resource, sampler=RecordRequestsAndTasks(), shutdown_on_exit=False)
        # The OTLP exporters take the whole signal URL when it is passed in, not the base.
        inner = span_exporter or OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces")
        tracer_provider.add_span_processor(BatchSpanProcessor(ScrubbingSpanExporter(inner)))
        trace.set_tracer_provider(tracer_provider)
        _providers.append(tracer_provider)

        reader = metric_reader or PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"))
        meter_provider = MeterProvider(
            resource=resource, metric_readers=[reader], views=metric_views(), shutdown_on_exit=False
        )
        metrics.set_meter_provider(meter_provider)
        _providers.append(meter_provider)
        atexit.register(shutdown)

        _opt_into_stable_http_conventions()
        _instrument()
        _set_up = True
    logger.info("OpenTelemetry is on for the %s role", role)
    return True


def shutdown(timeout: float = SHUTDOWN_SECONDS) -> None:
    """Send what this process still holds and stop its exporters, giving up after ``timeout`` seconds
    in all. Runs as the process exits. A Celery pool process leaves through os._exit, which runs no
    exit handlers: there the Celery instrumentation flushes both providers itself, on
    worker_process_shutdown, within a second.

    Each provider stops in a thread of its own: with the collector down, an export retries until
    its own timeout (OTEL_EXPORTER_OTLP_TIMEOUT, 10 s), and a stop can wait for two of them. The
    threads are daemons, so the process exits on time and drops what they hadn't sent."""
    deadline = time.monotonic() + timeout
    stopping = []
    while True:
        try:
            provider = _providers.pop()
        except IndexError:  # none left, or another call took the last
            break
        thread = threading.Thread(target=provider.shutdown, name="otel-shutdown", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # a Python that refuses new threads while it exits
            provider.shutdown()
            continue
        stopping.append(thread)
    for thread in stopping:
        thread.join(max(0.0, deadline - time.monotonic()))


class RecordRequestsAndTasks(Sampler):
    """Records a span with no parent in this process unless it is a client span, and a span inside
    one this process made as that one was.

    A caller's traceparent is no parent here, so a request that arrives with one marked "not
    sampled" is still recorded. A client span (a query, a Redis command, a call this process makes)
    with no parent here was made outside any request or task, and isn't. The caller's tracestate
    isn't carried into the span."""

    def should_sample(
        self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None
    ) -> SamplingResult:
        parent = get_current_span(parent_context).get_span_context()
        if parent.is_valid and not parent.is_remote:
            record = parent.trace_flags.sampled
        else:
            record = kind != SpanKind.CLIENT
        return SamplingResult(Decision.RECORD_AND_SAMPLE, attributes) if record else SamplingResult(Decision.DROP)

    def get_description(self) -> str:
        return "RecordRequestsAndTasks"


def metric_views() -> list[View]:
    """Keep only HTTP_METRIC_KEYS on a request's metrics, in either conventions (the module docstring)."""
    return [View(instrument_name="http.server.*", attribute_keys=set(HTTP_METRIC_KEYS))]


def _opt_into_stable_http_conventions() -> None:
    """Add ``http`` to OTEL_SEMCONV_STABILITY_OPT_IN, in place of ``http/dup`` (which reports the old
    conventions too), keeping any other signal named there. The instrumentations read it once, when
    the first of them is set up."""
    named = os.environ.get(SEMCONV_OPT_IN, "").split(",")
    kept = [signal.strip() for signal in named if signal.strip() and not signal.strip().startswith("http")]
    os.environ[SEMCONV_OPT_IN] = ",".join([*kept, "http"])


def _instrument() -> None:
    from opentelemetry.instrumentation.celery import CeleryInstrumentor
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.instrumentation.mysqlclient import MySQLClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    DjangoInstrumentor().instrument(excluded_urls=EXCLUDED_URLS)
    MySQLClientInstrumentor().instrument()
    RedisInstrumentor().instrument()
    CeleryInstrumentor().instrument()
    end_refused_sends()


def end_refused_sends() -> None:
    """Make ``Celery.send_task`` end the span of a send that raised (the module docstring says why).

    Task.apply_async and beat both send through it. A second call does nothing."""
    from celery.app.base import Celery

    send_task = Celery.send_task
    if getattr(send_task, "ends_refused_sends", False):
        return

    @functools.wraps(send_task)
    def send_task_ending_a_refused_send(app, name, *args, **kwargs):
        try:
            return send_task(app, name, *args, **kwargs)
        except BaseException as error:
            _end_refused_send(name, error)
            raise

    send_task_ending_a_refused_send.ends_refused_sends = True
    Celery.send_task = send_task_ending_a_refused_send


def _end_refused_send(name: str, error: BaseException) -> None:
    """End the span the Celery instrumentation started for this send, if it is still current, as its
    after_task_publish handler would have, and forget it. An Exception is recorded on the span as
    its status and an event; OpenTelemetry records none for KeyboardInterrupt or SystemExit.

    The span is found as the instrumentation's own handler finds it: the task by its name, then the
    entry it stored for the send, keyed (task id, True). That entry holds the span, so it is the
    one whose span is current in this thread (another thread's send has its own entry). There is
    none when the send failed before the instrumentation started a span, or for a task this process
    hasn't registered, whose span ends as soon as the instrumentation's handler returns."""
    from opentelemetry.instrumentation.celery import utils

    span = get_current_span()
    task = utils.retrieve_task_from_sender({"sender": name})
    pending = getattr(task, utils.CTX_KEY, None) or {}
    for (task_id, is_publish), (stored, activation, _) in list(pending.items()):
        if is_publish and stored is span:
            # Ends the span and makes current again what was current before it.
            activation.__exit__(type(error), error, error.__traceback__)
            utils.detach_context(task, task_id, is_publish=True)
            return


class ScrubbingSpanExporter(SpanExporter):
    """Sends each span to ``inner`` without personal data (the module docstring lists the rules)."""

    def __init__(self, inner: SpanExporter):
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([scrubbed(span) for span in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


def scrubbed(span: ReadableSpan) -> ReadableSpan:
    """A copy of ``span`` without personal data."""
    status = span.status
    if status.description:
        status = Status(status.status_code, scrub(status.description))
    return ReadableSpan(
        name=scrub(span.name),
        context=_without_trace_state(span.context),
        parent=_without_trace_state(span.parent),
        resource=span.resource,
        attributes=_scrubbed_attributes(span.attributes, span.kind),
        events=[
            Event(event.name, attributes=_scrubbed_attributes(event.attributes, None), timestamp=event.timestamp)
            for event in span.events
        ],
        links=[
            Link(_without_trace_state(link.context), _scrubbed_attributes(link.attributes, None)) for link in span.links
        ],
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def _without_trace_state(context: SpanContext | None) -> SpanContext | None:
    if context is None or not context.trace_state:
        return context
    return SpanContext(context.trace_id, context.span_id, context.is_remote, context.trace_flags, TraceState())


def _scrubbed_attributes(attributes, kind: SpanKind | None) -> dict:
    kept = {}
    for key, value in (attributes or {}).items():
        if key in DROPPED_KEYS or key.startswith(DROPPED_PREFIXES) or is_sensitive(key):
            continue
        if key in DROPPED_SERVER_KEYS:
            if kind is SpanKind.SERVER:
                continue
            # The database, cache or service a client span called: an address of ours, kept as it is.
            kept[key] = value
            continue
        kept[key] = _scrubbed_value(value)
    return kept


def _scrubbed_value(value):
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, (list, tuple)):
        return tuple(scrub(item) if isinstance(item, str) else item for item in value)
    return value
