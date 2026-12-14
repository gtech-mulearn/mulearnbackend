"""JSON log lines that carry the request context and never carry personal data or secrets.

Selected with LOG_FORMAT=json. Redaction works in three layers:

- **By key.** Any record attribute, extra key or mapping key that names a sensitive value
  (password, token, otp, email, phone, muid) is redacted, at any depth, as are variants such as
  accessToken, refresh_token or user_email. That covers a dict message and every mapping among a
  %-format message's arguments (``log.info("signed up %s", {"email": ...})``), which are redacted
  before the message is formatted. The record itself is never changed: other handlers see it as is.
- **By key, in exception and stack text.** A sensitive key followed by ``:`` or ``=`` and a value
  (``{'password': 'x'}``, ``email=a@b.in``) keeps the key and loses the value.
- **By value, everywhere.** Emails, Indian mobile numbers, bearer tokens and JWTs are replaced in
  every string of the line (the message, extra values, the exception and the stack), except the
  fixed fields (time, level, logger, request_id, user_id, trace_id).

Log ids, never personal data, in messages: the value patterns are a safety net, not a licence.
"""

import json
import logging
import re
from collections.abc import Mapping
from datetime import datetime, timezone

from building_blocks.observability import context

SENSITIVE = frozenset({"password", "token", "otp", "email", "phone", "muid"})
REDACTED = "[redacted]"

# Every attribute a plain LogRecord has; anything else on a record came from `extra`.
_STANDARD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime"}
# Fields the formatter writes itself, from the record or the context; never scanned for values.
_FIXED = frozenset({"time", "level", "logger", "request_id", "user_id", "trace_id"})

# Values that are personal data or credentials wherever they appear.
VALUE_PATTERNS = (
    re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),  # email
    re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)"),  # Indian mobile
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),  # bearer token
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),  # JWT
)
# A key, optionally quoted, then ":" or "=", then a quoted value or a bare one. A bare value stops at
# whitespace, separators and brackets; the value after a key that isn't sensitive is searched again.
_KEY_VALUE = re.compile(
    r"""(?P<key>(?P<quote>["']?)(?P<name>[A-Za-z_][\w-]*)(?P=quote)\s*[:=]\s*)"""
    r"""(?P<value>"[^"]*"|'[^']*'|[^\s,;&(){}\[\]"']+)"""
)


def is_sensitive(key: str) -> bool:
    words = re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key)).lower())
    return any(word in SENSITIVE for word in words)


def redact(value):
    if isinstance(value, Mapping):
        return {key: REDACTED if is_sensitive(key) else redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact(item) for item in value]
    return value


def redact_values(text: str) -> str:
    """``text`` with every email, Indian mobile number, bearer token and JWT replaced."""
    for pattern in VALUE_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def _redact_pairs(text: str) -> str:
    def replace(match: re.Match) -> str:
        value = match["value"]
        if not is_sensitive(match["name"]):
            # The value can hold pairs of its own: "detail='password=x'", "KeyError: password=x".
            return match["key"] + _redact_pairs(value)
        if value[:1] in "\"'":
            return f"{match['key']}{value[0]}{REDACTED}{value[0]}"
        return match["key"] + REDACTED

    return _KEY_VALUE.sub(replace, text)


def redact_key_values(text: str) -> str:
    """Traceback or stack ``text`` with the value after every sensitive ``key: value`` or ``key=value`` replaced.

    The source line under each ``File "...", line N`` is left alone: it is code, such as
    ``password = data.get("password")``, not data.
    """
    lines = []
    source_line = False
    for line in text.splitlines(keepends=True):
        lines.append(line if source_line else _redact_pairs(line))
        source_line = line.startswith('  File "')
    return "".join(lines)


def _redacted_args(args):
    """A copy of a record's %-format arguments with every mapping redacted by key."""
    if isinstance(args, Mapping):
        return redact(args)
    return tuple(redact(arg) if isinstance(arg, Mapping) else arg for arg in args)


def _scrub(value):
    """``value`` with the value patterns replaced in every string. Other objects become their str(), as
    json.dumps(default=str) would show them, so nothing escapes the patterns."""
    if isinstance(value, str):
        return redact_values(value)
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_values(str(value))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if isinstance(record.msg, Mapping) and not record.args:
            message = redact(record.msg)
        elif record.args:
            message = str(record.msg) % _redacted_args(record.args)
        else:
            message = str(record.msg)
        line = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")[:-6] + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "request_id": context.current_request_id(),
            "user_id": context.current_user_id(),
            "trace_id": None,  # set once tracing lands (issue 0043)
        }
        for key, value in vars(record).items():
            if key not in _STANDARD and key not in line:
                line[key] = REDACTED if is_sensitive(key) else redact(value)
        if record.exc_info:
            line["exception"] = redact_key_values(self.formatException(record.exc_info))
        if record.stack_info:
            line["stack"] = redact_key_values(self.formatStack(record.stack_info))
        line = {key: value if key in _FIXED else _scrub(value) for key, value in line.items()}
        return json.dumps(line, default=str, ensure_ascii=False)
