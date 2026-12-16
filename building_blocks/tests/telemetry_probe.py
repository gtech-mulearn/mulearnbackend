"""Run by test_telemetry.py in its own process: serve requests through mulearnbackend.wsgi or
mulearnbackend.asgi (the first argument: wsgi or asgi) with tracing and error reports on, run a
failing Celery task, and print what would have left the process, as JSON.

Its own process, because turning telemetry on instruments Django, MySQL, Redis and Celery for the
rest of the process. The exporters are swapped for in-memory ones and Sentry's transport for one
that keeps every item it is given (events, Sentry logs, sessions); everything else is the real
wiring, in the order wsgi.py or asgi.py runs it.

Each request's path and query also carry PATH_SECRET, which no scrub pattern recognises, as an
invite link's id or a reset token would be: only a rule that drops the whole path keeps it out.
The failing view also calls a server of the probe's own at a URL holding it, and the servers'
loggers (daphne's, its runserver's and gunicorn's) log what they would about a failed request.
"""

import asyncio
import http.client
import http.server
import json
import logging
import os
import sys
import threading
import types
from io import BytesIO
from unittest import mock
from wsgiref.util import setup_testing_defaults

# What a request can carry that must not leave the process.
MUID = "john.doe@mulearn"
EMAIL = "jane@example.com"
TOKEN = "probe-secret-token"
CLIENT_IP = "203.0.113.9"
FORWARDED_IP = "198.51.100.7"
USER_AGENT = "probe-agent/1.0"
# A path segment no scrub pattern recognises.
PATH_SECRET = "Pq7opaqueSegment"
QUERY = f"email={EMAIL}&token={TOKEN}&invite={PATH_SECRET}"
# Trace headers a caller can send: Sentry's, marked sampled, and the W3C ones, marked not sampled,
# each carrying a muid.
TRACE_HEADERS = {
    "sentry-trace": "0123456789abcdef0123456789abcdef-0123456789abcdef-1",
    "baggage": f"sentry-trace_id=0123456789abcdef0123456789abcdef,sentry-sampled=true,sentry-user_id={MUID}",
    "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-00",
    "tracestate": f"vendor=user-{MUID}",
}

# The requests, as (path, query): one whose view fails, one that succeeds, one no route matches.
REQUESTS = ((f"/probe/{MUID}/{PATH_SECRET}/", QUERY), ("/ok/", ""), (f"/missing/{MUID}/{PATH_SECRET}/", QUERY))
# A failed request's address, as the servers name it.
URI = f"/probe/{MUID}/{PATH_SECRET}/?{QUERY}"


def main(server):
    os.environ["DJANGO_SETTINGS_MODULE"] = "mulearnbackend.settings"

    from django.conf import settings
    from django.http import HttpResponse
    from django.urls import path
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from sentry_sdk.transport import Transport

    called = _serve_calls()

    def probe(request, muid, code):
        connection = http.client.HTTPConnection("127.0.0.1", called, timeout=10)
        connection.request("GET", f"/bot{code}/members/{muid}?token={TOKEN}#{code}")
        connection.getresponse().read()
        connection.close()
        logging.getLogger("probe").error("could not load %s for %s", muid, EMAIL)
        logging.getLogger("probe").info("looked up %s from %s", muid, CLIENT_IP)
        raise ValueError(f"no profile for {muid} (contact {EMAIL})")

    def ok(request):
        return HttpResponse("ok")

    probe_urls = types.ModuleType("telemetry_probe_urls")
    probe_urls.urlpatterns = [path("probe/<str:muid>/<str:code>/", probe), path("ok/", ok)]
    sys.modules["telemetry_probe_urls"] = probe_urls
    settings.ROOT_URLCONF = "telemetry_probe_urls"
    settings.ALLOWED_HOSTS = ["*"]
    settings.DEBUG = False
    settings.DEBUG_PROPAGATE_EXCEPTIONS = False
    memory = "django.core.cache.backends.locmem.LocMemCache"
    settings.CACHES = {"default": {"BACKEND": memory}, "state": {"BACKEND": memory, "LOCATION": "state"}}

    from opentelemetry import metrics

    from building_blocks.observability import otel, sentry

    # Made before telemetry is set up, as a module imported early makes its counters (the bot
    # heartbeat's, issue 0101): it must still be exported once it is.
    early = metrics.get_meter("telemetry_probe").create_counter("probe_early_counter")

    spans = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()
    real_otel_setup = otel.setup

    def otel_setup_in_memory(role):
        return real_otel_setup(role, span_exporter=spans, metric_reader=metric_reader)

    otel.setup = otel_setup_in_memory

    items = []
    envelope_headers = []

    class KeepItems(Transport):
        def capture_envelope(self, envelope):
            envelope_headers.append(plain(envelope.headers))
            for item in envelope.items:
                items.append({"type": item.type, "payload": item.get_bytes().decode("utf-8", "replace")})

    real_sentry_init = sentry.sentry_sdk.init

    def init_keeping_items(*args, **kwargs):
        kwargs["transport"] = KeepItems(kwargs)
        return real_sentry_init(*args, **kwargs)

    sentry.sentry_sdk.init = init_keeping_items

    if server == "wsgi":
        from mulearnbackend.wsgi import application

        statuses = [_call_wsgi(application, path_info, query) for path_info, query in REQUESTS]
    else:
        from mulearnbackend.asgi import application

        statuses = asyncio.run(_call_asgi_each(application))

    early.add(5, {"client": "probe"})
    _log_as_the_servers_do()

    from mulearnbackend.celery import app

    @app.task(name="telemetry_probe.fail")
    def fail(muid, email):
        raise ValueError(f"could not mail {muid} at {email}")

    task_failed = fail.apply(args=[MUID, EMAIL]).failed()
    refused_send = _refuse_a_send(fail)

    # The Celery instrumentation flushes on worker_process_shutdown, which a pool process sends
    # before os._exit: nothing else sends what it holds then.
    from celery.signals import worker_process_shutdown

    flushes_on_pool_exit = "_flush_providers" in repr(worker_process_shutdown.receivers)

    from opentelemetry import trace

    trace.get_tracer_provider().force_flush()
    sentry.sentry_sdk.flush()
    metrics = metric_reader.get_metrics_data()  # None when nothing was measured

    # The parent reads the last line of standard output.
    sys.stdout.write(
        json.dumps(
            {
                "statuses": statuses,
                "task_failed": task_failed,
                "refused_send": refused_send,
                "flushes_on_pool_exit": flushes_on_pool_exit,
                "middleware": list(settings.MIDDLEWARE),
                "spans": [
                    {
                        "name": span.name,
                        "kind": span.kind.name,
                        "attributes": plain(dict(span.attributes)),
                        "status": span.status.description,
                        "events": [{"name": e.name, "attributes": plain(dict(e.attributes))} for e in span.events],
                        "resource": plain(dict(span.resource.attributes)),
                        "trace_state": span.context.trace_state.to_header(),
                        "parent_trace_state": span.parent.trace_state.to_header() if span.parent else "",
                    }
                    for span in spans.get_finished_spans()
                ],
                "metrics": plain(json.loads(metrics.to_json())) if metrics else {},
                "sentry_items": items,
                "sentry_envelope_headers": envelope_headers,
                "events": [json.loads(item["payload"]) for item in items if item["type"] == "event"],
            }
        )
        + "\n"
    )


def _log_as_the_servers_do():
    """Log what daphne, its runserver and gunicorn log about a failed request, the same way."""
    # The request lines: channels' runserver logs a 500 at ERROR, gunicorn's access log every request.
    runserver_line = "HTTP %(method)s %(path)s %(status)s [%(time_taken).2f, %(client)s]"
    values = {"method": "GET", "path": URI, "status": 500, "time_taken": 0.05, "client": f"{CLIENT_IP}:5555"}
    logging.getLogger("django.channels.server").error(runserver_line, values)
    logging.getLogger("gunicorn.access").setLevel(logging.INFO)  # as gunicorn sets it
    logging.getLogger("gunicorn.access").info('%(h)s "%(r)s" %(s)s', {"h": CLIENT_IP, "r": f"GET {URI}", "s": "500"})
    # gunicorn's own, in a worker: a request it failed to handle, by its method and URI.
    try:
        raise ConnectionResetError("peer reset")
    except ConnectionResetError:
        logging.getLogger("gunicorn.error").exception("Error handling request %s %s", "GET", URI)
    # daphne's own: an application that outlived its connection, by the request's repr, two
    # WebSocket consumers' crashes (Sentry's only way to hear of one), one for a path with no route,
    # and a port it couldn't listen on.
    connection = f"<WebRequest at 0x7f00 method=GET uri={URI} clientproto=HTTP/1.1>"
    logging.getLogger("daphne.server").warning(
        "Application instance %r for connection %s took too long to shut down and was killed.", "<Task>", connection
    )
    for crash in (
        RuntimeError(f"consumer failed for {MUID}"),
        ValueError(f"No route found for path 'ws/probe/{PATH_SECRET}/'."),
    ):
        logging.getLogger("daphne.server").error("Exception inside application: %s", crash, exc_info=crash)
    logging.getLogger("daphne.server").critical("Listen failure: %s", "Address already in use.")


def _refuse_a_send(task):
    """Send ``task`` through the real Celery instrumentation, inside a span, while two other sends of
    it are in flight (the instrumentation holds an entry for each, one stored before the send's own
    and one after): once to a broker that refuses it, and once with a message that can't be made,
    before the instrumentation starts a span. Return what raised, whether the span around them is
    current and open afterwards, whether any span is current after it, which sends the
    instrumentation still holds, and which of those in flight are still open. The sends go over an
    in-memory connection, never the configured broker.
    """
    import kombu
    from opentelemetry import trace
    from opentelemetry.instrumentation.celery import utils

    tracer = trace.get_tracer("telemetry_probe")
    in_flight = {}

    def hold(task_id):
        # A send of the task in flight in another thread: the instrumentation holds its entry.
        span = in_flight[task_id] = tracer.start_span(task_id)
        utils.attach_context(task, task_id, span, trace.use_span(span, end_on_exit=True), None, is_publish=True)

    def refuse(self, *args, **kwargs):
        hold("in-flight-later")  # stored after the refused send's own entry
        raise ConnectionError("broker down")

    def refuse_the_message(*args, **kwargs):
        raise ValueError("no message")

    hold("in-flight")
    publish = kombu.Producer.publish
    kombu.Producer.publish = refuse
    raised = []
    try:
        with tracer.start_as_current_span("around the send") as around, kombu.Connection("memory://") as connection:
            try:
                task.apply_async(args=[MUID, EMAIL], retry=False, connection=connection)
            except ConnectionError:  # Celery wraps it in kombu's error only on its own connection
                raised.append("publish")
            # Refused before the instrumentation starts a span: nothing of its is current.
            with mock.patch.object(task.app.amqp, "create_task_message", refuse_the_message):
                try:
                    task.apply_async(args=[MUID, EMAIL], retry=False, connection=connection)
                except ValueError:
                    raised.append("message")
            around_is_current = trace.get_current_span() is around
            around_open = around.is_recording()
    finally:
        kombu.Producer.publish = publish
    held = sorted(task_id for task_id, _ in getattr(task, utils.CTX_KEY, None) or {})
    in_flight_open = sorted(task_id for task_id, span in in_flight.items() if span.is_recording())
    for task_id, span in in_flight.items():
        utils.detach_context(task, task_id, is_publish=True)
        span.end()
    return {
        "raised": raised,
        "around_is_current": around_is_current,
        "around_open": around_open,
        "span_current_after": trace.get_current_span().get_span_context().is_valid,
        "held": held,
        "in_flight_open": in_flight_open,
    }


def _serve_calls():
    """Start a server on 127.0.0.1 that answers every GET with 200; return its port."""

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


def _call_wsgi(application, path_info, query):
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path_info,
        "QUERY_STRING": query,
        "RAW_URI": f"{path_info}?{query}" if query else path_info,
        "REMOTE_ADDR": CLIENT_IP,
        "HTTP_X_FORWARDED_FOR": FORWARDED_IP,
        "HTTP_USER_AGENT": USER_AGENT,
        "HTTP_AUTHORIZATION": f"Bearer {TOKEN}",
        "HTTP_COOKIE": f"session={TOKEN}",
        "wsgi.input": BytesIO(b""),
        **{"HTTP_" + name.upper().replace("-", "_"): value for name, value in TRACE_HEADERS.items()},
    }
    setup_testing_defaults(environ)
    statuses = []
    b"".join(application(environ, lambda status, headers, exc_info=None: statuses.append(status)))
    return int(statuses[0].split()[0])


async def _call_asgi_each(application):
    return [await _call_asgi(application, path_info, query) for path_info, query in REQUESTS]


async def _call_asgi(application, path_info, query):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path_info,
        "raw_path": path_info.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"user-agent", USER_AGENT.encode()),
            (b"x-forwarded-for", FORWARDED_IP.encode()),
            (b"authorization", f"Bearer {TOKEN}".encode()),
            (b"cookie", f"session={TOKEN}".encode()),
            *((name.encode(), value.encode()) for name, value in TRACE_HEADERS.items()),
        ],
        "client": (CLIENT_IP, 5555),
        "server": ("testserver", 80),
    }
    inbox = [{"type": "http.request", "body": b"", "more_body": False}]
    sent = []

    async def receive():
        if inbox:
            return inbox.pop()
        await asyncio.sleep(3600)  # never disconnects; the response ends the call

    async def send(message):
        sent.append(message)

    await application(scope, receive, send)
    return next(message["status"] for message in sent if message["type"] == "http.response.start")


def plain(value):
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


if __name__ == "__main__":
    main(sys.argv[1])
