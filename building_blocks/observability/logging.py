"""JSON log lines that carry the request context and never carry personal data or secrets.

Selected with LOG_FORMAT=json. Redaction works in three layers:

- **By key.** Any record attribute, extra key or mapping key that names a sensitive value
  (password, token, otp, email, phone, muid) is redacted, at any depth, as are variants such as
  accessToken, refresh_token or user_email. That covers a dict message and every mapping among a
  %-format message's arguments (``log.info("signed up %s", {"email": ...})``), which are redacted
  before the message is formatted. The record itself is never changed: other handlers see it as is.
- **By key, in text.** A sensitive key followed by ``:`` or ``=`` and a value (``{'password': 'x'}``,
  ``email=a@b.in``, ``?token=x&``, ``'otp': ['1234']``) keeps the key and loses the value, in every
  string of the line: the message, extra values, the exception and the stack. A quoted value ends
  at its closing quote, not at an escaped one, and a list or dict at its matching bracket, over as
  many lines as it takes (a request body formatted by json.dumps(indent=4)).
- **By value, everywhere.** Emails (also URL-encoded), Indian mobile numbers, bearer tokens and JWTs
  are replaced in every string of the line.

Neither touches the fixed fields (time, level, logger, request_id, user_id, trace_id). Both scans
take time linear in the text, so a long string from a request can't stall the worker.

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
# The logger whose lines hold a whole request: path, auth claims and body (mulearnbackend/middlewares.py).
# Log files keep them; telemetry never sends them (sentry.py ignores this logger), since no pattern
# can tell a name or free text in a body apart.
REQUEST_DUMP_LOGGER = "django.exception_info"

# Every attribute a plain LogRecord has; anything else on a record came from `extra`.
_STANDARD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime"}
# Fields the formatter writes itself, from the record or the context; never scanned for values.
_FIXED = frozenset({"time", "level", "logger", "request_id", "user_id", "trace_id"})

# Values that are personal data or credentials wherever they appear.
# Each starts only where its lookbehind allows, at most once per run of the characters it scans, so
# a search takes time linear in the text.
VALUE_PATTERNS = (
    re.compile(r"(?<![\w.+%-])[\w.+%-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+"),  # email, also URL-encoded
    # Indian mobile: 10 digits from 6-9, maybe after +91, 91 or 0; not inside a longer id such as a hex one.
    re.compile(r"(?<![0-9A-Za-z])(?:(?:\+?91|0)[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?![0-9A-Za-z])"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),  # bearer token
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),  # JWT
)
# A muid (name@mulearn, also URL-encoded), as a URL path or an error message names a person by it.
# Only data that leaves the process (scrub) loses it: a log line carries the request's user id and
# redacts a muid by key. Not followed by a domain, which makes it an email (VALUE_PATTERNS).
MUID_PATTERN = re.compile(r"(?i)(?<![\w.+%-])[\w.+%-]+(?:@|%40)mulearn(?![\w-]|\.[\w-])")
# Also only in data that leaves the process: an IP address, IPv4 or IPv6 (a rate-limit key in a
# Redis command names the caller by theirs). Not a time such as 12:30:45, nor a MAC address, nor a
# bare "::". A four-part version (4.2.7.1) reads as an address too: sentry.py doesn't scrub the
# fields that name the build and its packages.
IP_PATTERNS = (
    re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
    re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}(?![\w:])"),
    re.compile(
        r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6}::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?"
        r"|::[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})(?![\w:])"
    ),
)
# A URL of any scheme (https, wss, redis, amqp) loses the user and password before its host (up to
# the last "@", as urllib and redis-py read it, so a password may hold one, or a quote), and keeps
# only its origin. Its path runs to the next space or double quote, past a single quote (O'Brien);
# a quoted URL loses its closing quote. The path urllib3 and requests put in an error ("Max retries
# exceeded with url: /path"), past a quote too, is dropped, and an absolute URL there ("Not Found for url: https://...")
# keeps its origin. An outgoing call's path can hold a token (the auth server's
# token-verification/<token>/) or a member's id. A scheme is at most 16 characters, which keeps the
# search linear. channels' "No route found for path '...'" loses the WebSocket path it names.
_SCHEME = r"[a-z][a-z0-9+.-]{0,15}://"
URL_USERINFO = re.compile(rf"""(?i)\b({_SCHEME})[^/?#\s"]+@""")
URL_PATH = re.compile(rf"""(?i)\b({_SCHEME}[^/?#\s'"]*)[/?#][^\s"]*""")
URL_IN_ERROR = re.compile(rf"""(?i)\b((?:with|for) url: )(?!{_SCHEME})[^\s"]+""")
ROUTE_IN_ERROR = re.compile(r"""(?i)\b(no route found for path )(?:'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")""")
# A Discord webhook's token in a path with no origin (/api/webhooks/<id>/<token>, also under a
# version: /api/v10/webhooks/...).
WEBHOOK_TOKEN = re.compile(r"(?i)(/api/(?:v\d+/)?webhooks/\d+/)[\w-]+")
# The value a MySQL error quotes back: Duplicate entry 'D'Souza Ann-1122' for key ..., Incorrect
# integer value: 'x' for column ... (and Truncated incorrect DOUBLE value: ...), Invalid utf8mb4
# character string: '...', Cannot convert string '...' from binary to utf8mb4, and the statement a
# syntax error quotes (near '...' at line 1). Only MySQL's own wording starts one, so another
# message's "value: '...'" is left as it is. MySQL doesn't escape a quote inside it, so the value
# runs to the last quote before " for key", " for column", " at line" or " from <charset> to" within
# 256 characters (the value may hold that text too), across lines, as an entry or a statement can
# hold a newline.
# MySQL quotes at most 192 characters; the bound keeps the search linear. In Python's repr of the
# error's arguments a quote may be escaped (\'), when the value holds a double quote, and a value
# may start after an escaped newline (\nDuplicate entry). With no such end after it (Truncated
# incorrect DOUBLE value: 'x'), or past the bound, SQL_QUOTED_REST takes the rest of the line. The
# quote stays, so the message still reads as the driver's.
_SQL_START = r"(?i)(?:\b|(?<=\\n))"
SQL_QUOTED_VALUE = re.compile(
    _SQL_START + r"(duplicate entry|incorrect \w+ value:?|near|cannot convert string)\s*\\?'[\s\S]{0,256}\\?'"
    r"(?= for (?:key|column)\b| at line \d| from \w+ to \w)"
)
SQL_QUOTED_REST = re.compile(
    _SQL_START + r"(duplicate entry|incorrect \w+ value:|invalid \w+ character string:|cannot convert string)"
    rf"\s*\\?'(?!{re.escape(REDACTED)}')[^\n]*"
)
# A key, optionally quoted, then ":" or "=". It starts only after a character that can't be part of
# a name, so a long run of word characters is scanned once, not once per character.
_KEY = re.compile(r"""(?<![\w-])(?P<quote>["']?)(?P<name>[A-Za-z_][\w-]*)(?P=quote)\s*[:=]\s*""")
# The pieces a value after a sensitive key is read in. A quoted string, also as bytes, runs to its
# closing quote past any escaped one (JSON's "a\"b", repr's 'it\'s'), or to the end of the text.
# Each alternative starts on a different character, so a match never backtracks.
_STRING = re.compile(r"""b?"(?:[^"\\]|\\[\s\S])*(?:"|\\?\Z)|b?'(?:[^'\\]|\\[\s\S])*(?:'|\\?\Z)""")
_BARE = re.compile(r"""[^\s,;&(){}\[\]"']+""")
_INSIDE = re.compile(r"""[^"'\[\]{}()]+""")
_OPEN = {"[": "]", "{": "}", "(": ")"}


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


def _value_end(text: str, start: int) -> tuple[int, str] | None:
    """Where the value that starts at ``start`` ends, and the quote to keep around [redacted].

    A string runs to its closing quote; a list, dict or tuple to its matching bracket, past
    nested ones and brackets inside strings, or to the end of the text; anything else up to
    whitespace, a separator or a bracket. None if no value starts there.
    """
    if string := _STRING.match(text, start):
        return string.end(), string[0].lstrip("b")[0]
    if text[start : start + 1] not in _OPEN:
        bare = _BARE.match(text, start)
        return (bare.end(), "") if bare else None
    closers = []
    position = start
    while position < len(text):
        character = text[position]
        if character in _OPEN:
            closers.append(_OPEN[character])
            position += 1
        elif character in "])}":
            if character == closers[-1]:
                closers.pop()
            position += 1
            if not closers:
                break
        elif character in "\"'":  # a string always matches: it runs to the end if it isn't closed
            position = _STRING.match(text, position).end()
        else:
            position = _INSIDE.match(text, position).end()
    return position, ""


def _redact_pairs(text: str) -> str:
    """``text`` with the value after every sensitive key replaced, in one pass.

    After a key that isn't sensitive the scan goes on from its value, which can hold pairs of its
    own: "detail='password=x'", "KeyError: password=x". After a sensitive key its whole value is
    skipped, however many lines it takes.
    """
    parts = []
    position = 0
    while key := _KEY.search(text, position):
        parts.append(text[position : key.end()])
        position = key.end()
        if not is_sensitive(key["name"]):
            continue
        value = _value_end(text, position)
        if value is None:
            continue
        position, quote = value
        parts.append(f"{quote}{REDACTED}{quote}")
    parts.append(text[position:])
    return "".join(parts)


def redact_key_values(text: str) -> str:
    """``text`` with the value after every sensitive ``key: value`` or ``key=value`` replaced.

    A value can run over several lines, as a request body formatted by json.dumps(indent=4) does,
    so the lines are scanned together, except in a traceback: each ``File "...", line N`` header
    starts a new scan, so no value runs into it, and the source line under it is left alone,
    because it is code, such as ``password = data.get("password")``, not data.
    """
    parts = []
    chunk = []

    def scan_chunk():
        lines = "".join(chunk)
        body = lines.rstrip("\r\n")
        parts.append(_redact_pairs(body) + lines[len(body) :])
        chunk.clear()

    source_line = False
    for line in text.splitlines(keepends=True):
        frame_header = line.startswith('  File "')
        if source_line:
            scan_chunk()
            parts.append(line)
        else:
            if frame_header:
                scan_chunk()
            chunk.append(line)
        source_line = frame_header
    scan_chunk()
    return "".join(parts)


def _redacted_args(args):
    """A copy of a record's %-format arguments with every mapping redacted by key."""
    if isinstance(args, Mapping):
        return redact(args)
    return tuple(redact(arg) if isinstance(arg, Mapping) else arg for arg in args)


def _scrub_text(text: str) -> str:
    return redact_values(redact_key_values(text))


def _scrub_export_text(text: str) -> str:
    # The user and password first: the key rules would read "user:password@host" as a key and value.
    text = URL_USERINFO.sub(rf"\1{REDACTED}@", text)
    text = MUID_PATTERN.sub(REDACTED, _scrub_text(text))
    for pattern in IP_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = URL_PATH.sub(rf"\1/{REDACTED}", text)
    text = URL_IN_ERROR.sub(rf"\1{REDACTED}", text)
    text = ROUTE_IN_ERROR.sub(rf"\1'{REDACTED}'", text)
    text = WEBHOOK_TOKEN.sub(rf"\1{REDACTED}", text)
    text = SQL_QUOTED_VALUE.sub(rf"\1 '{REDACTED}'", text)
    return SQL_QUOTED_REST.sub(rf"\1 '{REDACTED}'", text)


def scrub(value):
    """``value`` with personal data and secrets removed, for data that leaves the process another
    way than a log line (otel.py, sentry.py): the rules a log line follows (a mapping key that names
    a sensitive value loses its value; every string loses sensitive pairs and the value patterns),
    and every string also loses muids."""
    return _scrub(redact(value), _scrub_export_text)


def _scrub(value, scrub_text=_scrub_text):
    """``value`` with sensitive pairs and the value patterns replaced in every string. Other objects
    become their str(), as json.dumps(default=str) would show them, so nothing escapes either."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {key: _scrub(item, scrub_text) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item, scrub_text) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_text(str(value))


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
            "trace_id": context.current_trace_id(),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD and key not in line:
                line[key] = REDACTED if is_sensitive(key) else redact(value)
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            line["stack"] = self.formatStack(record.stack_info)
        # Every string but the fixed fields loses its sensitive pairs and values here.
        line = {key: value if key in _FIXED else _scrub(value) for key, value in line.items()}
        return json.dumps(line, default=str, ensure_ascii=False)
