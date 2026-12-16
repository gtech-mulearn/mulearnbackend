"""Traces, metrics and error reports (issue 0043): what leaves the process, and when.

The first tests serve requests through the real mulearnbackend.wsgi and mulearnbackend.asgi, and run a
failing task, with both turned on, in a process of their own (telemetry_probe.py), and check everything
they would have sent. The others check each part in this process without turning anything on for the
rest of the suite.
"""

import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timezone

import pytest
from django.conf import settings
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import Decision
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
    set_span_in_context,
)

from building_blocks.observability import context, otel, sentry
from building_blocks.observability.logging import REDACTED, REQUEST_DUMP_LOGGER, JsonFormatter, scrub
from building_blocks.tests import telemetry_probe

# What the probe's requests and task carry that must not leave the process.
LEAKS = (
    telemetry_probe.MUID,
    "john.doe",
    telemetry_probe.EMAIL,
    "%40",
    telemetry_probe.TOKEN,
    telemetry_probe.PATH_SECRET,
    telemetry_probe.CLIENT_IP,
    telemetry_probe.FORWARDED_IP,
    "probe-agent",
)


@pytest.fixture(scope="module", params=["wsgi", "asgi"])
def probe(request):
    shown = subprocess.run(
        [sys.executable, "-m", "building_blocks.tests.telemetry_probe", request.param],
        cwd=settings.BASE_DIR,
        env={
            **os.environ,
            "OTEL_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "",
            "SENTRY_DSN": "https://public@sentry.example.invalid/1",
            "RELEASE": "probe-1",
            "SENTRY_AGENT_HINTS": "0",
        },
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert shown.returncode == 0, shown.stderr[-3000:]
    return json.loads(shown.stdout.strip().splitlines()[-1])


def _points(probe):
    return {
        metric["name"]: metric["data"]["data_points"]
        for resource in probe["metrics"]["resource_metrics"]
        for scope in resource["scope_metrics"]
        for metric in scope["metrics"]
    }


# ── the whole path, through wsgi.py and asgi.py ─────────────────────────────


def test_the_tracing_middleware_is_in_the_application_the_server_makes(probe):
    assert probe["middleware"][0].startswith("opentelemetry.instrumentation.django")
    assert probe["statuses"] == [500, 200, 404]
    assert probe["task_failed"] is True


def test_a_request_span_names_its_route_and_not_its_path(probe):
    server = {span["name"]: span["attributes"] for span in probe["spans"] if span["kind"] == "SERVER"}
    url_keys = {"http.target", "http.url", "url.full", "url.path", "url.query", "client.address"}

    # A request no route matched is named by its method alone.
    assert set(server) == {"GET probe/<str:muid>/<str:code>/", "GET ok/", "GET"}
    assert server["GET probe/<str:muid>/<str:code>/"]["http.route"] == "probe/<str:muid>/<str:code>/"
    assert server["GET probe/<str:muid>/<str:code>/"]["http.response.status_code"] == 500
    assert server["GET"]["http.response.status_code"] == 404
    for attributes in server.values():
        assert not url_keys & set(attributes)


def test_spans_and_metrics_name_the_service_and_its_role(probe):
    resource = probe["spans"][0]["resource"]

    assert resource["service.name"] == "mulearnbackend"
    assert resource["service.namespace"] == "mulearn"
    assert resource["mulearn.role"] == "web"
    assert resource["deployment.environment"] == settings.MULEARN_ENV
    assert '"service.name": "mulearnbackend"' in json.dumps(probe["metrics"])


def test_a_requests_metrics_keep_only_its_method_status_and_route(probe):
    # A 404 or a request a middleware answered would otherwise carry its raw path and query.
    points = _points(probe)
    by_status = {
        point["attributes"]["http.response.status_code"]: point for point in points["http.server.request.duration"]
    }

    assert set(by_status) == {500, 200, 404}
    assert by_status[500]["attributes"]["http.route"] == "probe/<str:muid>/<str:code>/"
    assert "http.route" not in by_status[404]["attributes"]
    for name in ("http.server.request.duration", "http.server.active_requests"):
        for point in points[name]:
            assert set(point["attributes"]) <= otel.HTTP_METRIC_KEYS


def test_a_counter_made_before_setup_is_exported_with_its_attributes(probe):
    # As the bot heartbeat's are (modules/integrations/services/heartbeat.py, issue 0101).
    [point] = _points(probe)["probe_early_counter"]

    assert (point["attributes"], point["value"]) == ({"client": "probe"}, 5)


@pytest.mark.parametrize("part", ["spans", "metrics", "sentry_items", "sentry_envelope_headers"])
def test_nothing_personal_leaves(probe, part):
    sent = json.dumps(probe[part])

    assert [leak for leak in LEAKS if leak in sent] == []


def test_sentry_gets_events_and_session_counts_only(probe):
    # Never a Sentry log: sentry-sdk 3 would send every INFO record as one, unscrubbed. Never a span
    # either, though each request's sentry-trace header says "sampled": spans carry the raw URL.
    assert {item["type"] for item in probe["sentry_items"]} <= {"event", "sessions"}


def test_an_outgoing_calls_breadcrumb_names_only_the_host_it_called(probe):
    # The failing view called the probe's server at a path no scrub pattern recognises.
    crumbs = [
        crumb["data"]
        for event in probe["events"]
        for crumb in (event.get("breadcrumbs") or {}).get("values", [])
        if crumb.get("type") == "http"
    ]

    assert crumbs
    assert {data.get("url.full") for data in crumbs} == {f"http://{REDACTED}"}  # 127.0.0.1
    assert all(set(data) <= sentry.HTTP_CRUMB_KEYS | sentry.HTTP_CRUMB_URL_KEYS for data in crumbs)


def test_a_callers_trace_headers_set_nothing_that_is_sent(probe):
    # traceparent still names the trace, though it says "not sampled": the request is recorded.
    # tracestate and Sentry's baggage are the caller's to fill.
    server = [span for span in probe["spans"] if span["kind"] == "SERVER"]

    assert {span["trace_state"] for span in probe["spans"]} == {""}
    assert {span["parent_trace_state"] for span in probe["spans"]} == {""}
    assert {span["attributes"].get("http.route") for span in server} >= {"probe/<str:muid>/<str:code>/"}
    for headers in probe["sentry_envelope_headers"]:
        assert "user_id" not in json.dumps(headers.get("trace", {}))


def test_sentry_gets_the_exception_scrubbed_with_the_request_method_only(probe):
    [error] = [
        event
        for event in probe["events"]
        if event.get("exception") and event["exception"]["values"][-1]["value"].startswith("no profile")
    ]

    assert error["exception"]["values"][-1]["value"] == "no profile for [redacted] (contact [redacted])"
    assert error["request"] == {"method": "GET"}
    assert "user" not in error
    assert error["release"] == "probe-1"
    assert error["environment"] == settings.MULEARN_ENV


def test_sentry_gets_an_error_log_as_an_event(probe):
    [logged] = [event for event in probe["events"] if event.get("logger") == "probe"]

    assert logged["logentry"]["formatted"] == "could not load [redacted] for [redacted]"


def test_sentry_gets_daphnes_errors_a_websocket_consumers_crash_among_them(probe):
    # Only channels' runserver lines are ignored. daphne's errors are events, scrubbed.
    errors = [event for event in probe["events"] if event.get("logger") == "daphne.server"]

    assert [error["logentry"]["formatted"] for error in errors] == [
        "Exception inside application: consumer failed for [redacted]",
        f"Exception inside application: No route found for path '{REDACTED}'.",
        "Listen failure: Address already in use.",
    ]
    assert [error["exception"]["values"][-1]["value"] for error in errors[:2]] == [
        "consumer failed for [redacted]",
        f"No route found for path '{REDACTED}'.",
    ]


def test_sentry_gets_gunicorns_error_without_the_request_it_names(probe):
    [error] = [event for event in probe["events"] if event.get("logger") == "gunicorn.error"]

    assert error["logentry"] == {"message": "Error handling request %s %s"}
    assert "extra" not in error
    assert error["exception"]["values"][-1]["value"] == "peer reset"


def test_the_servers_lines_are_no_breadcrumbs(probe):
    # daphne's warning names the request's repr, path and query, before its crash reports.
    categories = {
        crumb.get("category")
        for event in probe["events"]
        for crumb in (event.get("breadcrumbs") or {}).get("values", [])
    }

    servers = {name for name in categories if name and name.split(".")[0] in ("daphne", "gunicorn")}
    assert servers | (categories & {"django.channels.server"}) == set()


def test_sentry_gets_a_failing_task_scrubbed(probe):
    [failed] = [event for event in probe["events"] if event.get("transaction") == "telemetry_probe.fail"]

    assert failed["exception"]["values"][-1]["value"] == "could not mail [redacted] at [redacted]"


def test_sentry_never_gets_the_error_middlewares_request_dump(probe):
    # It holds the request's body; the exception it describes is reported without it.
    assert "EXCEPTION INFO" not in json.dumps(probe["sentry_items"])


# ── spans ───────────────────────────────────────────────────────────────────


def exported(name="GET api/x/<str:muid>/", kind=SpanKind.SERVER, attributes=None, event=None, status=None):
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.ScrubbingSpanExporter(memory)))
    with provider.get_tracer(__name__).start_as_current_span(name, kind=kind, attributes=attributes) as span:
        if event:
            span.add_event("exception", event)
        if status:
            span.set_status(status)
    provider.shutdown()
    [span] = memory.get_finished_spans()
    return span


def test_a_span_loses_its_url_caller_headers_and_sensitive_keys():
    span = exported(
        attributes={
            "http.route": "api/x/<str:muid>/",
            "http.target": "/api/x/john@mulearn/?email=a@b.in",
            "http.url": "http://h/api/x/john@mulearn/",
            "url.full": "http://h/api/x/john@mulearn/",
            "url.path": "/api/x/john@mulearn/",
            "url.query": "token=abc",
            "client.address": "203.0.113.9",
            "http.client_ip": "203.0.113.9",
            "net.peer.ip": "203.0.113.9",
            "network.peer.address": "203.0.113.9",
            "user_agent.original": "Mozilla",
            "http.user_agent": "Mozilla",
            "http.request.header.authorization": ("Bearer abc",),
            "enduser.id": "42",
            "user.email": "a@b.in",
            "app.reset_token": "abc",
            "http.status_code": 500,
        }
    )

    assert dict(span.attributes) == {"http.route": "api/x/<str:muid>/", "http.status_code": 500}


def test_a_span_and_its_links_lose_the_callers_tracestate():
    from opentelemetry.trace import Link, NonRecordingSpan, SpanContext, TraceFlags, TraceState, set_span_in_context

    state = TraceState([("vendor", "user-john.doe@mulearn")])
    remote = SpanContext(0x1234, 0x5678, is_remote=True, trace_flags=TraceFlags(1), trace_state=state)
    provider = TracerProvider()
    spans = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(otel.ScrubbingSpanExporter(spans)))
    tracer = provider.get_tracer(__name__)

    with tracer.start_as_current_span(
        "work",
        context=set_span_in_context(NonRecordingSpan(remote)),
        links=[Link(remote, {"note": "jane@example.com"})],
    ):
        pass
    provider.shutdown()

    [span] = spans.get_finished_spans()
    assert span.context.trace_id == 0x1234  # still the caller's trace
    assert (span.context.trace_state.to_header(), span.parent.trace_state.to_header()) == ("", "")
    assert span.links[0].context.trace_state.to_header() == ""
    assert span.links[0].attributes == {"note": REDACTED}


def test_a_client_span_keeps_the_address_of_what_it_called():
    span = exported("SELECT", kind=SpanKind.CLIENT, attributes={"net.peer.ip": "10.0.0.5", "db.system": "mysql"})

    assert dict(span.attributes) == {"net.peer.ip": "10.0.0.5", "db.system": "mysql"}


def test_every_string_left_loses_personal_data():
    span = exported(
        name="GET /api/x/john@mulearn/",
        kind=SpanKind.INTERNAL,
        attributes={
            "db.statement": "SELECT id FROM user WHERE email = 'jane@example.com' AND muid = %s",
            "app.note": "sent to jane@example.com",
            "app.list": ("kept", "ann%40mulearn"),
            "app.count": 3,
        },
        event={"exception.message": "no user jane@example.com", "exception.type": "DoesNotExist"},
        status=Status(StatusCode.ERROR, "no profile for john@mulearn"),
    )

    assert span.name == f"GET /api/x/{REDACTED}/"
    assert dict(span.attributes) == {
        # A value written into a statement goes, by the key=value rule; so does a placeholder after one.
        "db.statement": f"SELECT id FROM user WHERE email = '{REDACTED}' AND muid = {REDACTED}",
        "app.note": f"sent to {REDACTED}",
        "app.list": ("kept", REDACTED),
        "app.count": 3,
    }
    assert dict(span.events[0].attributes) == {
        "exception.message": f"no user {REDACTED}",
        "exception.type": "DoesNotExist",
    }
    assert span.status.description == f"no profile for {REDACTED}"


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        (
            "/api/v1/dashboard/profile/user-profile/john.doe@mulearn/",
            f"/api/v1/dashboard/profile/user-profile/{REDACTED}/",
        ),
        ("john%40mulearn", REDACTED),
        ("rank of Ann-1@MuLearn.", f"rank of {REDACTED}."),
        ("write to a@mulearn.org", f"write to {REDACTED}"),  # an email, by the email pattern
        ("x@mulearnx", "x@mulearnx"),
    ],
)
def test_scrub_removes_muids(text, scrubbed):
    assert scrub(text) == scrubbed


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        (
            "GET 'be-state:1:rate_limit_external_api_203.0.113.9'",
            f"GET 'be-state:1:rate_limit_external_api_{REDACTED}'",
        ),
        ("from 2001:db8::1 and ::1", f"from {REDACTED} and {REDACTED}"),
        ("2001:0db8:85a3:0000:0000:8a2e:0370:7334", REDACTED),
        ("::ffff:198.51.100.7", f"::ffff:{REDACTED}"),
        ("at 12:30:45, mac aa:bb:cc:dd:ee:ff, Class::method", "at 12:30:45, mac aa:bb:cc:dd:ee:ff, Class::method"),
        ("a :: b, std::string", "a :: b, std::string"),
        (
            "(1062, \"Duplicate entry 'Ann Mary-1122' for key 'user.muid'\")",
            f"(1062, \"Duplicate entry '{REDACTED}' for key 'user.muid'\")",
        ),
        (
            "Incorrect integer value: 'x\\'y' for column 'age'",
            f"Incorrect integer value: '{REDACTED}' for column 'age'",
        ),
        ("Truncated incorrect DOUBLE value: 'abc'", f"Truncated incorrect DOUBLE value: '{REDACTED}'"),
        # MySQL doesn't escape a quote inside the value it quotes.
        (
            "(1062, \"Duplicate entry 'D'Souza Ann-1122' for key 'user.full_name'\")",
            f"(1062, \"Duplicate entry '{REDACTED}' for key 'user.full_name'\")",
        ),
        ("Truncated incorrect DOUBLE value: 'D'Souza'", f"Truncated incorrect DOUBLE value: '{REDACTED}'"),
        ("attribute 'value' of 'Foo' objects is not writable", "attribute 'value' of 'Foo' objects is not writable"),
        (
            "(1300, \"Invalid utf8mb4 character string: 'F09F98Pq7'\")",
            f"(1300, \"Invalid utf8mb4 character string: '{REDACTED}'",
        ),
        (
            "Cannot convert string 'Pq7\\xF0' from binary to utf8mb4",
            f"Cannot convert string '{REDACTED}' from binary to utf8mb4",
        ),
        # Only MySQL's wording starts a value.
        ("expected value: 'karma' for key 'kind'", "expected value: 'karma' for key 'kind'"),
        ("bad value: 'karma'", "bad value: 'karma'"),
        (
            "Incorrect datetime value: '2026-13-01' for column 'created_at' at row 1",
            f"Incorrect datetime value: '{REDACTED}' for column 'created_at' at row 1",
        ),
        (
            "Incorrect string value: '\\xF0\\x9F\\x98\\x80' for column 'bio' at row 1",
            f"Incorrect string value: '{REDACTED}' for column 'bio' at row 1",
        ),
        # A double quote in the value: Python's repr of the error's arguments escapes the quotes.
        (
            str((1062, "Duplicate entry 'Ann \"Annie\" Mary-1' for key 'user.full_name'")),
            f"(1062, 'Duplicate entry '{REDACTED}' for key \\'user.full_name\\'')",
        ),
        (
            "Duplicate entry 'Ann\nMary-1' for key 'user.full_name'",
            f"Duplicate entry '{REDACTED}' for key 'user.full_name'",
        ),
        # A value holding the text that ends one, and one after an escaped newline in a repr.
        (
            "Duplicate entry 'a' for key 'b' for key 'user.muid'",
            f"Duplicate entry '{REDACTED}' for key 'user.muid'",
        ),
        (
            "warning\\nDuplicate entry 'Ann Mary-1' for key 'user.full_name'",
            f"warning\\nDuplicate entry '{REDACTED}' for key 'user.full_name'",
        ),
        (
            "You have an error in your SQL syntax; near 'Ann Mary' WHERE id = 3' at line 1",
            f"You have an error in your SQL syntax; near '{REDACTED}' at line 1",
        ),
    ],
)
def test_scrub_removes_ip_addresses_and_the_values_a_mysql_error_quotes(text, scrubbed):
    assert scrub(text) == scrubbed


@pytest.mark.parametrize(
    ("text", "scrubbed"),
    [
        # An absolute URL keeps its origin.
        ("POST https://discord.com/api/v10/webhooks/1234567890/SECRET-x", f"POST https://discord.com/{REDACTED}"),
        ("GET http://auth:8000/token-verification/abc.def/ failed", f"GET http://auth:8000/{REDACTED} failed"),
        ("see https://mulearn.org?ref=Pq7", f"see https://mulearn.org/{REDACTED}"),
        ("at https://mulearn.org.", "at https://mulearn.org."),
        # Any scheme, and a URL with no host.
        ("wss://gateway.discord.gg/?v=10&encoding=Pq7", f"wss://gateway.discord.gg/{REDACTED}"),
        ("redis://redis:6379/0 and amqp://rabbit//", f"redis://redis:6379/{REDACTED} and amqp://rabbit/{REDACTED}"),
        ("https:///api/x/Pq7", f"https:///{REDACTED}"),
        # The user and password before the host, with or without a dot in the host.
        ("redis://:Pq7pw@redis:6379/0", f"redis://{REDACTED}@redis:6379/{REDACTED}"),
        ("https://bot:Pq7pw@discord.com/api/x", f"https://{REDACTED}@discord.com/{REDACTED}"),
        ("https://bot:Pq7pw@discord/api/x", f"https://{REDACTED}@discord/{REDACTED}"),
        ("https://mulearn.org?next=a@b", f"https://mulearn.org/{REDACTED}"),
        # An "@" or a quote in the password (urllib and redis-py read up to the last "@").
        ("redis://:p@ss@redis:6379/0", f"redis://{REDACTED}@redis:6379/{REDACTED}"),
        ("amqp://bot:pa'ss@rabbit//", f"amqp://{REDACTED}@rabbit/{REDACTED}"),
        # A quote in the path.
        ("GET https://mulearn.org/api/users/O'Brien-Pq7/ failed", f"GET https://mulearn.org/{REDACTED} failed"),
        # The WebSocket path channels names when no route matches.
        ("No route found for path 'ws/probe/Pq7/'.", f"No route found for path '{REDACTED}'."),
        # Both kinds of quote in it: repr escapes the single ones.
        ("No route found for path 'ws/x\\'y\"z/Pq7/'.", f"No route found for path '{REDACTED}'."),
        # The URL urllib3 and requests put in an error.
        (
            "HTTPSConnectionPool(host='a', port=443): Max retries exceeded with url: /token-verification/abc/ (Caused",
            f"HTTPSConnectionPool(host='a', port=443): Max retries exceeded with url: {REDACTED} (Caused",
        ),
        (
            "404 Client Error: Not Found for url: /api/guilds/1/members/42",
            f"404 Client Error: Not Found for url: {REDACTED}",
        ),
        # A quote in it (requests keeps one as it is).
        (
            "Max retries exceeded with url: /v1/people/O'Brien-Pq7/?invite=Pq7 (Caused by X)",
            f"Max retries exceeded with url: {REDACTED} (Caused by X)",
        ),
        # An absolute URL there keeps its origin, as everywhere else.
        (
            "404 Client Error: Not Found for url: https://discord.com/api/v10/webhooks/1/SECRET",
            f"404 Client Error: Not Found for url: https://discord.com/{REDACTED}",
        ),
        # A Discord webhook's path with no origin.
        ("/api/webhooks/1234567890/SECRET-webhook_TOKEN?wait=true", f"/api/webhooks/1234567890/{REDACTED}?wait=true"),
        ("/api/v10/webhooks/1234567890/SECRET-webhook_TOKEN", f"/api/v10/webhooks/1234567890/{REDACTED}"),
    ],
)
def test_scrub_removes_an_outgoing_calls_path(text, scrubbed):
    assert scrub(text) == scrubbed


# ── turning it on ───────────────────────────────────────────────────────────


@pytest.fixture
def no_global_change(monkeypatch):
    """Fail if setup() changes the process's providers or instruments a library."""

    def refuse(*args, **kwargs):
        raise AssertionError("setup() changed the process")

    monkeypatch.setattr(otel.trace, "set_tracer_provider", refuse)
    monkeypatch.setattr(otel.metrics, "set_meter_provider", refuse)
    monkeypatch.setattr(otel, "_instrument", refuse)
    monkeypatch.setattr(otel, "_set_up", False)


def test_off_unless_otel_enabled(settings, no_global_change):
    settings.OTEL_ENABLED = False

    assert otel.setup("web") is False


def test_an_unknown_role_is_refused(settings, no_global_change):
    settings.OTEL_ENABLED = False

    with pytest.raises(ValueError, match="Unknown role 'api'"):
        otel.setup("api")


@pytest.mark.parametrize(
    ("configured", "base"),
    [("", "http://localhost:4318"), ("http://collector:4318/", "http://collector:4318")],
)
def test_on_it_sends_each_signal_to_its_own_url_once(settings, monkeypatch, configured, base):
    settings.OTEL_ENABLED = True
    monkeypatch.delenv(otel.SEMCONV_OPT_IN, raising=False)  # restored after: setup() sets it
    settings.OTEL_EXPORTER_OTLP_ENDPOINT = configured
    endpoints, providers, at_exit = [], [], []
    monkeypatch.setattr(otel, "_set_up", False)
    monkeypatch.setattr(otel, "_providers", [])
    monkeypatch.setattr(otel.atexit, "register", at_exit.append)
    monkeypatch.setattr(otel, "_instrument", lambda: None)
    monkeypatch.setattr(otel, "OTLPSpanExporter", lambda endpoint: endpoints.append(endpoint) or InMemorySpanExporter())
    monkeypatch.setattr(otel, "OTLPMetricExporter", lambda endpoint: endpoints.append(endpoint))
    monkeypatch.setattr(otel, "PeriodicExportingMetricReader", lambda exporter: _reader())
    monkeypatch.setattr(otel.trace, "set_tracer_provider", providers.append)
    monkeypatch.setattr(otel.metrics, "set_meter_provider", providers.append)

    try:
        assert otel.setup("worker") is True
        assert otel.setup("worker") is False
        # Read before they stop: stopping unregisters a provider's own exit handler.
        own_exit_handlers = [provider._atexit_handler for provider in providers]
    finally:
        for provider in providers:
            provider.shutdown()

    assert endpoints == [f"{base}/v1/traces", f"{base}/v1/metrics"]
    assert providers[0].resource.attributes["mulearn.role"] == "worker"
    assert isinstance(providers[0].sampler, otel.RecordRequestsAndTasks)
    assert os.environ[otel.SEMCONV_OPT_IN] == "http"
    # Each stops through shutdown(), with its deadline, not through its own exit handler.
    assert at_exit == [otel.shutdown]
    assert own_exit_handlers == [None, None]


def _parent(*, remote, sampled):
    span = NonRecordingSpan(SpanContext(1, 2, is_remote=remote, trace_flags=TraceFlags(int(sampled))))
    return set_span_in_context(span)


@pytest.mark.parametrize(
    ("kind", "parent", "recorded"),
    [
        # A request, also one whose caller's traceparent says "not sampled", a task, and beat's send.
        (SpanKind.SERVER, None, True),
        (SpanKind.SERVER, {"remote": True, "sampled": False}, True),
        (SpanKind.CONSUMER, {"remote": True, "sampled": False}, True),
        (SpanKind.PRODUCER, None, True),
        # A query inside one, and one outside any (the relay's poll, a health check's ping).
        (SpanKind.CLIENT, {"remote": False, "sampled": True}, True),
        (SpanKind.CLIENT, None, False),
        (SpanKind.CLIENT, {"remote": True, "sampled": True}, False),
        # Inside a span this process didn't record.
        (SpanKind.CLIENT, {"remote": False, "sampled": False}, False),
        (SpanKind.INTERNAL, {"remote": False, "sampled": False}, False),
    ],
)
def test_requests_and_tasks_are_recorded_and_a_query_outside_them_is_not(kind, parent, recorded):
    context = _parent(**parent) if parent else None
    decision = otel.RecordRequestsAndTasks().should_sample(context, 1, "x", kind=kind).decision

    assert decision == (Decision.RECORD_AND_SAMPLE if recorded else Decision.DROP)


def test_the_relays_idle_poll_is_not_traced_and_a_requests_query_is():
    exported = InMemorySpanExporter()
    provider = TracerProvider(sampler=otel.RecordRequestsAndTasks(), shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exported))
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("SELECT outbox_event", kind=SpanKind.CLIENT):
        pass
    with tracer.start_as_current_span("GET ok/", kind=SpanKind.SERVER):
        with tracer.start_as_current_span("SELECT user", kind=SpanKind.CLIENT):
            pass

    assert sorted(span.name for span in exported.get_finished_spans()) == ["GET ok/", "SELECT user"]


def test_a_request_metric_keeps_only_its_listed_keys_in_either_conventions():
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], views=otel.metric_views())
    meter = provider.get_meter("test")
    old = {"http.method": "GET", "http.status_code": 404, "http.target": "/x/john@mulearn/?t=1", "http.host": "a"}
    meter.create_histogram("http.server.duration").record(1, old)
    meter.create_counter("bot_heartbeats").add(1, {"client": "discord-bot"})

    exported = json.loads(reader.get_metrics_data().to_json())
    provider.shutdown()
    attributes = {
        metric["name"]: metric["data"]["data_points"][0]["attributes"]
        for resource in exported["resource_metrics"]
        for scope in resource["scope_metrics"]
        for metric in scope["metrics"]
    }

    assert attributes == {
        "http.server.duration": {"http.method": "GET", "http.status_code": 404},
        "bot_heartbeats": {"client": "discord-bot"},
    }


@pytest.mark.parametrize(
    ("named", "result"),
    [(None, "http"), ("", "http"), ("http/dup", "http"), ("database, http/dup", "database,http"), ("http", "http")],
)
def test_the_stable_http_conventions_are_named_and_other_signals_kept(monkeypatch, named, result):
    if named is None:
        monkeypatch.delenv(otel.SEMCONV_OPT_IN, raising=False)
    else:
        monkeypatch.setenv(otel.SEMCONV_OPT_IN, named)

    otel._opt_into_stable_http_conventions()

    assert os.environ[otel.SEMCONV_OPT_IN] == result


def _reader():
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    return InMemoryMetricReader()


def test_sentry_is_off_without_a_dsn(settings, monkeypatch):
    settings.SENTRY_DSN = ""
    monkeypatch.setattr(sentry, "_set_up", False)
    monkeypatch.setattr(sentry.sentry_sdk, "init", lambda **kwargs: pytest.fail("Sentry started"))

    assert sentry.setup() is False


def test_sentry_sends_no_logs_no_redis_keys_and_no_trace_headers(settings, monkeypatch):
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.integrations.redis import RedisIntegration

    settings.SENTRY_DSN = "https://public@sentry.example.invalid/1"
    options = {}
    monkeypatch.setattr(sentry, "_set_up", False)
    monkeypatch.setattr(sentry.sentry_sdk, "init", lambda **kwargs: options.update(kwargs))
    ignored = []
    monkeypatch.setattr(sentry, "ignore_logger_for_events", lambda name: ignored.append(("events", name)))
    monkeypatch.setattr(sentry, "ignore_logger", lambda name: ignored.append(("logs", name)))

    assert sentry.setup() is True

    [logging_integration] = options["integrations"]
    assert isinstance(logging_integration, LoggingIntegration)
    assert logging_integration._logs_handler is None
    assert logging_integration._event_handler.level == logging.ERROR
    assert [type(integration) for integration in options["disabled_integrations"]] == [RedisIntegration]
    assert options["trace_propagation_targets"] == []
    assert options["before_send_log"]({"body": "x"}, {}) is None
    # No span, whatever a request's sentry-trace header says.
    assert options["traces_sampler"]({"parent_sampled": True}) == 0
    assert options["before_send_span"]({"name": "GET /x/", "attributes": {"url.full": "/x/"}}, {}) == sentry.EMPTY_SPAN
    # Neither the request dump nor OpenTelemetry's export errors (one per batch) become events.
    for kind in ("events", "logs"):
        assert {(kind, REQUEST_DUMP_LOGGER), (kind, sentry.OTEL_LOGGERS)} <= set(ignored)
        # Nor do the servers' lines, which carry a request's raw path and query.
        assert {(kind, name) for name in sentry.SERVER_LOGGERS} <= set(ignored)


def test_a_span_sentry_would_still_send_has_no_name_or_attributes():
    # sentry-sdk 3 sends a span whatever before_send_span returns; never_sample keeps them from it.
    code = textwrap.dedent(
        f"""
        import json
        import sentry_sdk
        from sentry_sdk.transport import Transport
        from building_blocks.observability.sentry import before_send_span

        items = []

        class Keep(Transport):
            def capture_envelope(self, envelope):
                items.extend(item.get_bytes().decode() for item in envelope.items)

        sentry_sdk.init(
            dsn="https://public@sentry.example.invalid/1",
            transport=Keep,
            default_integrations=False,
            traces_sampler=lambda context: 1.0,
            before_send_span=before_send_span,
        )
        with sentry_sdk.start_span(name="GET /reset/{telemetry_probe.TOKEN}/") as span:
            span.set_attribute("url.full", "http://h/reset/{telemetry_probe.TOKEN}/")
        sentry_sdk.flush()
        print(json.dumps(items))
        """
    )
    shown = subprocess.run(
        [sys.executable, "-c", code],
        cwd=settings.BASE_DIR,
        env={**os.environ, "SENTRY_AGENT_HINTS": "0"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert shown.returncode == 0, shown.stderr[-3000:]
    sent = json.loads(shown.stdout.strip().splitlines()[-1])

    assert sent  # the span was sent
    assert telemetry_probe.TOKEN not in json.dumps(sent)
    assert "/reset/" not in json.dumps(sent)


def test_an_outgoing_calls_breadcrumb_keeps_only_its_method_status_and_origin():
    # As sentry-sdk 3's stdlib integration makes it, and with the keys another integration uses.
    crumb = {
        "type": "http",
        "category": "httplib",
        "data": {
            "http.request.method": "POST",
            "url.full": "https://discord.com/api/v10/webhooks/123/SECRETtoken?wait=true#x",
            "url.query": "wait=true",
            "url.fragment": "x",
            "url.path": "/api/v10/webhooks/123/SECRETtoken",
            "http.response.status_code": 204,
            "reason": "No Content",
        },
    }
    other = {
        "type": "http",
        "data": {
            "url": "http://localhost:8000/bot1:abc/send",
            "method": "GET",
            "http.query": "q=1",
            "http.fragment": "f",
        },
    }

    assert sentry.before_breadcrumb(crumb, {})["data"] == {
        "http.request.method": "POST",
        "url.full": "https://discord.com",
        "http.response.status_code": 204,
        "reason": "No Content",
    }
    assert sentry.before_breadcrumb(other, {})["data"] == {"url": "http://localhost", "method": "GET"}


def test_a_requests_repr_is_replaced_wherever_it_appears():
    event = {
        "extra": {"request": "<WSGIRequest: GET '/reset/MTIz/c1x9-4f7e/?next=/x'>"},
        "logentry": {"formatted": "Invalid HTTP_HOST header for <ASGIRequest: GET '/p/abc/'>"},
        "message": "denied <rest_framework.request.Request: POST '/api/v1/x/q7f/'>",
    }

    sent = sentry.before_send(event, {})

    assert sent["extra"] == {"request": sentry.REQUEST}
    assert sent["logentry"]["formatted"] == f"Invalid HTTP_HOST header for {sentry.REQUEST}"
    assert sent["message"] == f"denied {sentry.REQUEST}"


def test_before_send_keeps_the_release_and_package_versions():
    # A four-part version reads as an IP address; the server's name doesn't name the build.
    event = {
        "release": "4.2.7.1",
        "modules": {"django": "4.2.7.1"},
        "environment": "production",
        "server_name": "10.0.0.12",
    }

    assert sentry.before_send(event, {}) == {
        "release": "4.2.7.1",
        "modules": {"django": "4.2.7.1"},
        "environment": "production",
        "server_name": REDACTED,
    }


def test_a_callers_sentry_trace_headers_are_removed_before_the_application_sees_them():
    seen = {}

    def application(environ, start_response):
        seen["wsgi"] = {key for key in environ if key.startswith("HTTP_")}
        return []

    environ = {"HTTP_SENTRY_TRACE": "x", "HTTP_BAGGAGE": "y", "HTTP_TRACEPARENT": "z", "HTTP_HOST": "h"}
    sentry.wsgi_without_sentry_trace(application)(environ, None)

    async def asgi_application(scope, receive, send):
        seen["asgi"] = {name for name, _ in scope["headers"]}

    scope = {"type": "http", "headers": [(b"sentry-trace", b"x"), (b"Baggage", b"y"), (b"traceparent", b"z")]}
    import asyncio

    asyncio.run(sentry.asgi_without_sentry_trace(asgi_application)(scope, None, None))

    assert seen == {"wsgi": {"HTTP_TRACEPARENT", "HTTP_HOST"}, "asgi": {b"traceparent"}}


def test_each_process_starts_its_own_telemetry(monkeypatch):
    from celery.signals import beat_init, worker_init, worker_process_init

    import mulearnbackend.celery  # noqa: F401  connects the handlers

    started = []
    monkeypatch.setattr(otel, "setup", lambda role: started.append(f"otel {role}"))
    monkeypatch.setattr(sentry, "setup", lambda: started.append("sentry"))
    monkeypatch.setattr("building_blocks.cache.warn_if_state_evicts", lambda: None)

    worker_init.send(sender=None)
    worker_process_init.send(sender=None)
    beat_init.send(sender=None)

    assert started == ["sentry", "otel worker", "otel beat", "sentry"]


def test_a_pool_process_sends_its_errors_before_it_exits(monkeypatch):
    # It leaves through os._exit, which runs no exit handlers. OpenTelemetry flushes there through
    # the Celery instrumentation (the probe checks it is connected); shutting it down here too
    # would only make that flush find stopped exporters.
    from celery.signals import worker_process_shutdown

    import mulearnbackend.celery  # noqa: F401  connects the handlers

    stopped = []
    monkeypatch.setattr(otel, "shutdown", lambda: stopped.append("otel"))
    monkeypatch.setattr("sentry_sdk.flush", lambda timeout=None: stopped.append(f"sentry within {timeout} s"))

    worker_process_shutdown.send(sender=None, pid=1, exitcode=0)

    assert stopped == ["sentry within 2 s"]


def test_a_send_the_broker_refused_ends_its_span_and_leaves_nothing_behind(probe):
    # The Celery instrumentation ends a send's span only once the message is out: without
    # end_refused_sends it would stay current, unsent, and held in the instrumentation's table.
    # Made inside a span, with sends of the task in flight whose entries were stored before and after
    # its own: only its own goes, and the span around it is current and open again. A send refused
    # before the instrumentation started a span ends nothing.
    assert probe["refused_send"] == {
        "raised": ["publish", "message"],
        "around_is_current": True,
        "around_open": True,
        "span_current_after": False,
        "held": ["in-flight", "in-flight-later"],
        "in_flight_open": ["in-flight", "in-flight-later"],
    }
    [sent] = [span for span in probe["spans"] if span["kind"] == "PRODUCER"]
    assert sent["name"] == "apply_async/telemetry_probe.fail"
    assert sent["status"] == "ConnectionError: broker down"
    assert [event["name"] for event in sent["events"]] == ["exception"]


def test_refused_sends_are_ended_once_whatever_calls_setup(monkeypatch):
    from celery.app.base import Celery

    monkeypatch.setattr(Celery, "send_task", Celery.send_task)
    otel.end_refused_sends()
    wrapped = Celery.send_task
    otel.end_refused_sends()

    assert Celery.send_task is wrapped
    assert wrapped.ends_refused_sends is True


def test_a_pool_process_flushes_opentelemetry_through_the_celery_instrumentation(probe):
    assert probe["flushes_on_pool_exit"] is True


def test_shutdown_stops_each_provider_once(monkeypatch):
    class Provider:
        def __init__(self):
            self.stopped = 0

        def shutdown(self):
            self.stopped += 1

    providers = [Provider(), Provider()]
    monkeypatch.setattr(otel, "_providers", list(providers))

    otel.shutdown()
    otel.shutdown()

    assert [provider.stopped for provider in providers] == [1, 1]


def test_shutdown_gives_up_after_its_timeout_with_the_collector_down(monkeypatch):
    # An export retries until its own timeout, and a stop can wait for two: the stop doesn't.
    released = threading.Event()

    class Stuck:
        def shutdown(self):
            released.wait(3)

    monkeypatch.setattr(otel, "_providers", [Stuck(), Stuck()])

    started = time.monotonic()
    otel.shutdown(timeout=0.3)
    took = time.monotonic() - started
    released.set()

    assert took < 1.5


# ── Sentry's hooks ──────────────────────────────────────────────────────────


def test_before_send_keeps_the_method_and_scrubs_the_rest():
    at = datetime(2026, 12, 16, tzinfo=timezone.utc)
    event = {
        "timestamp": at,
        "request": {
            "method": "POST",
            "url": "http://h/api/x/john@mulearn/",
            "query_string": "token=abc",
            "headers": {"Authorization": "Bearer abc"},
            "cookies": {"session": "abc"},
            "data": {"full_name": "Ann Mary"},
            "env": {"REMOTE_ADDR": "203.0.113.9"},
        },
        "user": {"id": "42", "email": "a@b.in"},
        "exception": {"values": [{"type": "ValueError", "value": "no profile for john@mulearn"}]},
        "logentry": {"message": "could not load %s", "params": ["jane@example.com"]},
        "extra": {"password": "hunter2", "note": "call 9876543210", "count": 2},
    }

    sent = sentry.before_send(event, {})

    assert sent["timestamp"] is at
    assert sent["request"] == {"method": "POST"}
    assert "user" not in sent
    assert sent["exception"]["values"][0]["value"] == f"no profile for {REDACTED}"
    assert sent["logentry"] == {"message": "could not load %s", "params": [REDACTED]}
    assert sent["extra"] == {"password": REDACTED, "note": f"call {REDACTED}", "count": 2}


def test_before_send_names_an_error_on_an_unresolved_path_by_neither_path_nor_muid():
    event = {"transaction": "/nope/john@mulearn/", "transaction_info": {"source": "url"}}
    routed = {"transaction": "/api/x/{muid}/", "transaction_info": {"source": "route"}}

    assert sentry.before_send(event, {})["transaction"] == sentry.UNRESOLVED
    assert sentry.before_send(routed, {})["transaction"] == "/api/x/{muid}/"


def test_before_send_keeps_an_event_without_a_request_as_it_is_shaped():
    assert sentry.before_send({"message": "boom", "level": "error"}, {}) == {"message": "boom", "level": "error"}


@pytest.mark.parametrize("name", ["gunicorn.error", "gunicorn"])
def test_a_gunicorn_error_keeps_its_template_only(name):
    event = {
        "logger": name,
        "logentry": {"message": "Error handling request %s %s", "params": ["GET", "/x/Pq7"], "formatted": "x"},
        "extra": {"uri": "/x/Pq7"},
    }

    assert sentry.before_send(event, {}) == {"logger": name, "logentry": {"message": "Error handling request %s %s"}}


@pytest.mark.parametrize("name", ["gunicorn.error", "gunicorn.access", "gunicorn", "daphne.server", "daphne"])
def test_a_servers_own_line_is_no_breadcrumb(name):
    assert sentry.before_breadcrumb({"type": "log", "category": name, "message": "uri=/x/Pq7"}, {}) is None


def test_another_loggers_error_keeps_its_message_and_breadcrumbs():
    entry = {"message": "Listen failure: %s", "params": ["Address already in use."], "formatted": "Listen failure"}

    for name in ("daphne.server", "gunicornish"):
        assert sentry.before_send({"logger": name, "logentry": dict(entry)}, {})["logentry"] == entry
    assert sentry.before_breadcrumb({"type": "log", "category": "daphnelike", "message": "kept"}, {}) is not None


def test_before_breadcrumb_scrubs_it():
    crumb = {"message": "GET /api/x/john@mulearn/", "data": {"token": "abc", "status": 200}, "category": "http"}

    assert sentry.before_breadcrumb(crumb, {}) == {
        "message": f"GET /api/x/{REDACTED}/",
        "data": {"token": REDACTED, "status": 200},
        "category": "http",
    }


def test_the_error_middleware_logs_its_dump_where_error_log_still_gets_it(caplog):
    from django.test import RequestFactory

    from mulearnbackend.middlewares import UniversalErrorHandlerMiddleware

    request = RequestFactory().post("/api/v1/x/", data="{}", content_type="application/json")
    middleware = UniversalErrorHandlerMiddleware(lambda request: None)
    middleware(request)
    with caplog.at_level(logging.ERROR, logger="django"):
        try:
            raise ValueError("boom")
        except ValueError as error:
            middleware.log_exception(request, error)

    assert caplog.records[-1].name == REQUEST_DUMP_LOGGER
    # A child of "django", whose error_log handler writes error.log (the Error Log page).
    assert logging.getLogger(REQUEST_DUMP_LOGGER).parent is logging.getLogger("django")


# ── trace ids in log lines ──────────────────────────────────────────────────


def test_a_log_line_carries_the_active_trace_id():
    formatter = JsonFormatter()
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", (), None)
    provider = TracerProvider()

    assert context.current_trace_id() is None
    assert json.loads(formatter.format(record))["trace_id"] is None
    with provider.get_tracer(__name__).start_as_current_span("work") as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
        assert context.current_trace_id() == trace_id
        assert json.loads(formatter.format(record))["trace_id"] == trace_id
    provider.shutdown()
