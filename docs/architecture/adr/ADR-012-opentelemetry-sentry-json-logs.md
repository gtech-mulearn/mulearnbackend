# ADR-012: OpenTelemetry, Sentry and JSON logs

Status: Accepted (amended on 2026-11-21)
Date: 2026-11-21 (first accepted 2026-11-17)
Implementation status at dev 7fd66060: not started. There is no OpenTelemetry or Sentry in `requirements.txt`; logs are plain Django logging.
Since issue 0043: OpenTelemetry traces and metrics (`building_blocks/observability/otel.py`) and Sentry (`sentry.py`) are built, each off until configured (`OTEL_ENABLED`, `SENTRY_DSN`). JSON logs carry the active `trace_id`.

## Context

Diagnosing a production problem needs correlated logs, metrics and traces at a cost an
open-source project can afford. India's CERT-In directions require 180 days of logs kept in
India, and observability vendors become data processors under privacy law.

## Options considered

- **OpenTelemetry SDK → collector → a managed Grafana stack, plus Sentry for errors.**
- **A self-hosted LGTM stack:** no third-party processors, but the team runs it.
- **SigNoz:** an all-in-one stack, but less familiar to contributors.

## Decision

- **Logs of record:** CloudWatch Logs in the production region, kept 400 days in ap-south-1. That
  covers the 180 days CERT-In requires and the one year the DPDP Rules require for certain logs;
  counsel may shorten it.
- **Metrics and traces:** OTel SDK → collector → Grafana Cloud.
- **Errors:** Sentry, with `send_default_pii=False` and a redaction filter.
- **Minimise what processors receive.** Grafana and Sentry receive no personal data:
  - no user identifiers as metric labels;
  - traces drop request bodies and query strings.
- **Logs** are JSON and carry `request_id` and the user UUID. People-facing identifiers such as
  muid are not logged.
- **Slow queries:** the RDS slow log and Performance Insights, plus a Django `execute_wrapper`
  that logs statements over 200 ms with the request id.
- **Tail sampling in the collector:** 5% of normal traces, and 100% of errors and slow requests.
- OTel instrumentation packages are pinned.

### Refinements (2026-11-21)

- Logs carry `request_id`, the user's UUID and `trace_id`. `muid` is never logged; an audited lookup from muid to UUID serves investigations.

### Refinements (2026-12-16, issue 0043)

- sentry-sdk 3 has no `send_default_pii`. Its `data_collection` option is set to collect nothing personal (no user, cookies, headers, bodies, query strings, database parameters, task arguments or local variables), and `before_send` keeps only a request's method and scrubs every string left.
- Traces drop a request's concrete path too, not only its query string: a path names a person by muid, and some hold a token or an invite link's id. A span keeps the route it matched (`http.route`).
- sentry-sdk 3 also sends every log record from INFO up as a Sentry log, which no `before_send` sees. That is turned off, and `before_send_log` drops any log that would still be sent: log records reach Sentry only as scrubbed events (ERROR and up) and breadcrumbs.
- Metrics aren't scrubbed, so a request's metrics keep an allowlist of attributes (method, status, route, scheme, protocol, error type), through the stable HTTP conventions and a view. That also bounds their cardinality: a caller can't make a time series per address.
- Exported strings also lose IP addresses, a URL's user, password, path and query, and the value a MySQL error quotes. The servers' request lines (channels' runserver, gunicorn's access log) never reach Sentry; their errors (a WebSocket consumer's crash) do, and gunicorn's without the request they name. A Celery send the broker refused has its span ended, not left current. Sentry's Redis integration is off, as its breadcrumbs name keys that hold IP addresses.
- Sentry sends no spans, even for a request whose `sentry-trace` header says "sampled" (sentry-sdk 3 follows the header when no sampler is set, and its spans carry raw URLs), and a request's `sentry-trace` and `baggage` headers are removed before Sentry reads them, so a caller can't set values in what error reports carry. Spans drop a caller's `tracestate` for the same reason.
- An outgoing call's breadcrumb keeps only its method, its status and the URL's origin, under whichever key the SDK uses (`url.full` in sentry-sdk 3): a path can hold a secret (a Discord webhook's or a bot's token) or a person's id.
- A query, command or outgoing call outside any request or task isn't traced (the outbox relay polls every second), and a stopping process gives its last export 5 seconds.
- Record ids (UUIDs) stay in exported strings, as in the logs: they are pseudonymous, and an error report needs the record it failed on. Names, muids, emails, phones, IP addresses and tokens don't.

## Consequences

- Vendor-neutral instrumentation at low cost.
- Every processor appears in the privacy processor inventory ([ADR-052](ADR-052-privacy-minors-erasure.md)).
- If counsel rejects foreign processors, fall back to the self-hosted stack.

## Revisit when

- Free-tier limits are exceeded, or residency advice changes.

## Related ADRs

[ADR-033](ADR-033-slos-and-burn-rate-alerts.md), [ADR-052](ADR-052-privacy-minors-erasure.md)
