"""The current request's id, user id and trace id, for log lines and error envelopes.

RequestContextMiddleware sets the request id for each request and clears both values after it.
Code that authenticates a user calls bind_user_id. Never put personal data here: ids only. The
trace id is the active OpenTelemetry span's, when tracing is on (building_blocks/observability/otel.py).
"""

from contextvars import ContextVar

from opentelemetry import trace

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
user_id: ContextVar[str | None] = ContextVar("user_id", default=None)


def current_request_id() -> str | None:
    return request_id.get()


def current_user_id() -> str | None:
    return user_id.get()


def bind_user_id(value: str | None) -> None:
    """Record the authenticated user's id for the rest of the current request."""
    user_id.set(value)


def current_trace_id() -> str | None:
    """The active span's trace id as 32 hex digits, or None when no span is recording one."""
    span_context = trace.get_current_span().get_span_context()
    return format(span_context.trace_id, "032x") if span_context.is_valid else None
