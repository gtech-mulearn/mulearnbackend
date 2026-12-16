# Reliability and observability

How the backend stays up, degrades instead of failing, and tells the maintainers when something is wrong. The decisions are:
- [ADR-006](adr/ADR-006-gunicorn-gthread-behind-nginx.md): timeouts and draining;
- [ADR-012](adr/ADR-012-opentelemetry-sentry-json-logs.md): telemetry;
- [ADR-023](adr/ADR-023-one-image-several-roles.md): bulkheads;
- [ADR-033](adr/ADR-033-slos-and-burn-rate-alerts.md): SLOs and alerts;
- [ADR-043](adr/ADR-043-redis-cache-and-state.md): Redis roles;
- [ADR-049](adr/ADR-049-deployment-platform-and-dr.md): recovery.

**Status at `dev` 7fd66060:**
- one web process with no request timeout or graceful drain;
- no OpenTelemetry, Sentry, SLOs or alerts;
- no heartbeat that would notice the Discord bot silently stop recording karma.

## High availability

- **At least two app nodes** in two availability zones once the second node joins, behind a load balancer that health-checks `/healthz/ready`. Losing one node loses capacity, not service.
- **RDS Multi-AZ** with point-in-time recovery ([10-infrastructure-and-deployment.md](10-infrastructure-and-deployment.md)).
- **Exactly one beat.** Every scheduled run claims its slot first, so a duplicate beat after a failover runs nothing twice.
- **One relay per node.** Claims use `SKIP LOCKED`, so either relay can carry the whole load.

## Timeouts, retries and circuit breakers

**Aligned timeouts.** A client retry never overlaps a request that is still running.

| Layer | App routes | Admin routes |
|---|---|---|
| nginx `proxy_read_timeout` | 10 s | 30 s |
| In-app deadline | 9 s | 29 s |
| Load balancer idle timeout | 35 s | 35 s |
| gunicorn `timeout` (backstop) | 35 s | 35 s |

- **Outbound calls** go through `building_blocks.http` only. Each named client has a connect and read timeout, bounded retries with jittered backoff for idempotent calls, and a circuit breaker that fails fast after repeated failures.
- **Retries are bounded everywhere:** HTTP clients, Celery tasks and outbox delivery. Nothing retries in a tight loop, so a dependency outage can't turn into a retry storm.
- **Bulkheads.** Separate queues and worker groups per workload keep a bulk import from starving OTP email or karma awards ([05-events-and-background-work.md](05-events-and-background-work.md)). Separate API pools come later, on their trigger ([ADR-023](adr/ADR-023-one-image-several-roles.md)).

## Degraded modes

Each dependency has a written degraded mode. Security state never sits on the evictable cache.

| Dependency down | What still works | What degrades | What never happens |
|---|---|---|---|
| `redis-cache` | Everything | Slower reads (cache misses go to MySQL) | Wrong data: nothing on the cache is the only copy |
| `redis-state` (broker and state) | Reads; commands that commit | Events wait in the outbox; authentication limiters fall back to a coarse in-process limiter; idempotency replays are unavailable | Lost events; authentication limits failing open |
| authserver | Requests with a valid access token | Login, OTP and refresh fail fast with 503 `dependency_unavailable` | 30-second hangs holding threads |
| Discord | Everything outside Discord | Discord sync and the reconciler retry later | Lost submissions: the reconciler catches up from channel history |
| Email or FCM | Everything | Notifications queue and retry | Duplicate sends after recovery (claim-first dedupe) |
| `mucoin-service` | Everything in core | Webhooks retry, then dead-letter | Any effect on karma, levels or ranks |
| MySQL primary | Nothing that writes | Multi-AZ failover; readiness fails, so nodes stop taking traffic | Partial writes: one transaction per use case |

## Failure isolation

- **A failure in one consumer** parks its deliveries in the dead letters and alerts. Other consumers of the same event are unaffected.
- **A failing scheduled job** misses its heartbeat and opens a ticket. It never blocks beat.
- **A slow partner or Discord call** happens in a worker, never on a request thread.

## Observability architecture

```mermaid
flowchart LR
  subgraph Backend
    WEB["web"]
    WRK["workers, relay, beat"]
  end
  WEB -->|"OTLP traces + metrics"| COL["OpenTelemetry collector<br/>tail sampling: 5% normal,<br/>100% errors and slow"]
  WRK -->|"OTLP"| COL
  COL --> GRAF["Grafana Cloud<br/>metrics, traces, dashboards, alerts"]
  WEB -->|"errors, no PII"| SEN["Sentry"]
  WRK -->|"errors, no PII"| SEN
  WEB -->|"JSON logs"| CWL["CloudWatch Logs<br/>logs of record, kept in India"]
  WRK -->|"JSON logs"| CWL
  RDS[("RDS")] -->|"slow log, Performance Insights"| CWL
  GRAF -->|"pages 07:00-23:00 IST"| ONCALL["on-call"]
  GRAF -->|"tickets, night alerts"| OPS["ops channel"]
```

**Logs:**
- JSON, carrying `request_id`, the user's UUID and `trace_id`;
- never request bodies, tokens, passwords, OTPs, emails, phone numbers or `muid`;
- kept long enough to cover the legal minimums for logs kept in India (see [ADR-012](adr/ADR-012-opentelemetry-sentry-json-logs.md)).

**Metrics and traces:**
- OpenTelemetry SDK → collector → Grafana Cloud;
- no user identifiers as metric labels;
- traces drop request bodies, query strings and the concrete path, and keep the route it matched (`http.route`).

**Errors:** Sentry, collecting nothing personal (`data_collection`) and scrubbing every string it sends (`before_send`).

**Database:**
- the RDS slow query log and Performance Insights;
- a Django `execute_wrapper` that logs any statement over 200 ms with its request id.

**Jobs and queues:**
- queue depth and age per queue;
- task runtime and failures;
- outbox lag (the oldest unpublished row);
- dead-letter count per consumer;
- schedule heartbeats.

## Metrics

**Technical:**

| Metric | Why |
|---|---|
| Request rate, error rate and latency (p50/p95/p99) per route family | The core SLIs |
| Database connections in use against the budget | The first scaling limit |
| Query duration and slow-query count | Regressions and missing indexes |
| Cache hit ratio per key family | Whether a cache earns its place |
| Queue depth and oldest-message age per queue | Backpressure |
| Task duration and failures per task | Broken jobs |
| Outbox lag and dead-letter count | Lost or stuck events |
| Worker and container restarts, memory and CPU per role | Leaks and crash loops |

**Business:**

| Metric | Why |
|---|---|
| Signups per hour and signup success rate | Campus events and funnel health |
| Active users (daily and monthly) | Load planning |
| Submissions per hour, by channel | Bot and app health |
| Approval latency (submission → appraisal) and appraiser-queue age | Community operations |
| Karma awarded per hour; reconciliation drift | Ledger correctness |
| Bot task-channel events processed per minute | Detects a silent bot outage |
| Event registrations | Event features |
| Achievement and level changes per hour | Gamification pipeline health |
| `mucoin-service` webhook deliveries and failures | The external consumer |

## SLOs and alerts

The first SLOs ([ADR-033](adr/ADR-033-slos-and-burn-rate-alerts.md)), over 30-day windows:

| SLI | Target | Alert |
|---|---|---|
| API availability (non-5xx) | 99.5% | Page on a fast burn (2% of the budget in 1 h) or a slow burn (5% in 6 h) |
| Award latency, approval → ledger entry | p95 ≤ 60 s | Page |
| Signup success | ≥ 99% | Ticket |
| Bot task-channel processing | events processed within 10 min of channel activity | Page by day, ops channel at night |
| Appraiser-queue age | oldest < 48 h | Ticket to community operations |
| Outbox lag | oldest unpublished < 5 min | Page |
| Scheduled-run heartbeats | ≤ 2 × interval | Ticket |
| Ledger reconciliation drift | 0 | Ticket during migration; page after a module's cut-over |

**Paging policy:**
- Pages go out only 07:00–23:00 IST, with a business-hours response target.
- Out of hours, alerts go to the ops channel.
- There is one named escalation person for the ledger and one for authentication.
- No page goes live without a runbook.

## OpenTelemetry and Sentry (issue 0043)

Both are off until configured, in every process:

| Setting | Effect |
|---|---|
| `OTEL_ENABLED=true` | traces and metrics over OTLP/HTTP |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | the collector's base URL; empty means `http://localhost:4318` |
| `SENTRY_DSN` | error reports to that Sentry project |
| `RELEASE` | the build Sentry names, such as the image tag |

`building_blocks/observability/otel.py` `setup(role)` names the service `mulearnbackend` in namespace `mulearn`, with `deployment.environment` (`MULEARN_ENV`) and `mulearn.role` (web, worker, beat or relay). It sends spans to `<endpoint>/v1/traces` and metrics to `<endpoint>/v1/metrics`: an OTLP exporter given an endpoint uses it as the whole URL, so the code adds the path. It traces Django requests (not `/healthz/`), MySQL statements, Redis commands and Celery tasks, and records every request and task: a caller's `traceparent` header can name a trace but can't mark it unsampled. A query, Redis command or outgoing call made outside any request or task (the outbox relay's poll every second, a health check's ping) isn't recorded: each would be a trace of one span, 86,000 a day from the relay alone. `sentry.py` `setup()` reports uncaught exceptions and log records at ERROR as events, keeps records from INFO up as breadcrumbs, and sends no record as a Sentry log. OpenTelemetry's own records (a collector that can't be reached logs one per export batch) are neither events nor breadcrumbs. Sentry sends no span: its sampler answers 0 even for a request whose `sentry-trace` header says "sampled", and `before_send_span` empties the name and attributes of any span left (sentry-sdk 3 can't drop one there). A request's `sentry-trace` and `baggage` headers are removed before Sentry reads them (`wsgi.py`, `asgi.py`), and Sentry adds no trace headers to outgoing HTTP calls (its Celery integration puts them in task messages, which stay in the broker). channels' runserver logs every 500 with its raw path and query: its lines are neither events nor breadcrumbs. The servers' own lines (gunicorn's, its access log among them, and daphne's) are no breadcrumbs. Their errors are events: daphne's report of a WebSocket consumer's crash, and gunicorn's `Error handling request %s %s`, which keeps its message's template only, since its values are the request's method and URI. gunicorn's master doesn't load the application, so its own lines (`WORKER TIMEOUT`) never reach Sentry.

Where each starts:
- the web: `mulearnbackend/wsgi.py` and `asgi.py`, before the application is made, because the Django instrumentation adds its middleware to `MIDDLEWARE`, which the application reads once. gunicorn imports `wsgi.py` in each worker (`preload_app` is off);
- a Celery worker: Sentry on `worker_init`, OpenTelemetry on `worker_process_init` in each pool process. The prefork pool (the default) and the solo pool send it; a worker started with `-P threads` sends no traces;
- beat: both on `beat_init`;
- the outbox relay (`manage.py outbox_relay`): both when it starts, with the role `relay`.

A process sends what it still holds as it exits, and gives up after 5 seconds (`SHUTDOWN_SECONDS`), so a collector that is down doesn't hold up a deploy. A pool process leaves through `os._exit`, which runs no exit handlers: on `worker_process_shutdown` it flushes Sentry (2 seconds at most), and the Celery instrumentation flushes OpenTelemetry (1 second). The Celery instrumentation ends a send's span only once the message is out, so a send the broker refused would leave its span current and never ended, and kept in the instrumentation's table. `otel.end_refused_sends()` wraps `Celery.send_task`, through which every send goes, and ends that span, with the error as its status when it is an `Exception`: the process's next query or send doesn't join its trace, and nothing is kept.

Nothing personal leaves the process:
- a span keeps the route a request matched (`http.route`, such as `api/v1/dashboard/profile/user-profile/<str:muid>/`) and loses its concrete path, query string, caller address, user agent, headers, user id and any attribute whose name says it is sensitive. It and its links lose the `tracestate` a caller sent;
- every string left in a span, a Sentry event or a breadcrumb is scrubbed by the JSON logs' rules (`scrub` in `building_blocks/observability/logging.py`), and also loses muids, IP addresses, the user and password in a URL, the path and query of a URL of any scheme (it keeps its origin), the path in a urllib3 or requests error, the WebSocket path in channels' `No route found for path`, a Discord webhook's token and the value a MySQL error quotes (`Duplicate entry '…'`, `Incorrect … value: '…'`, a quote inside it too, and the statement a syntax error quotes). A request's repr (`<WSGIRequest: GET '/path?query'>`, which Django's security loggers attach, or DRF's) becomes `<request>`, and an outgoing call's breadcrumb keeps only its method, its status and the URL's scheme and host. An event's release, environment and package versions aren't scrubbed, since a four-part version reads as an IP address;
- record ids (UUIDs, a user's among them) are kept, as in the JSON logs: they name no one without the database, and an error report is no use without the record it failed on;
- metrics aren't scrubbed, so a request's metrics keep only `HTTP_METRIC_KEYS` (method, status, route, scheme, protocol, error type). `setup` opts into the stable HTTP conventions (`OTEL_SEMCONV_STABILITY_OPT_IN=http`, keeping any other signal named there), whose request metrics carry no path, and a view keeps only those keys on every `http.server.*` instrument. Without them a 404, or a request a middleware answered, would carry its raw path and query in a metric;
- Sentry's `data_collection` collects no user, cookies, headers, bodies, query strings, database parameters, task arguments or local variables, and `before_send` keeps only a request's method and names an error on a path no route matched `unresolved`;
- Sentry's Redis integration is off: its breadcrumbs name each key, and a rate-limit key holds the caller's IP address. OpenTelemetry traces Redis commands without their arguments;
- the error middleware's request dump (path, auth claims and body, logger `django.exception_info`) stays in the log files: Sentry ignores that logger, and reports the exception it describes without it.

`building_blocks/tests/test_telemetry.py` serves a failing request, a working one and a 404 through `wsgi.py` and through `asgi.py` with both on, and runs a failing Celery task, in a process of its own, and checks every span, metric and Sentry envelope item it would have sent. `scripts/test.sh` turns both off for the rest of the suite, whatever `.env` says.
