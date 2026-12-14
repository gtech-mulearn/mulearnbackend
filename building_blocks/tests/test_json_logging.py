import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings

from building_blocks.observability import context
from building_blocks.observability.logging import REDACTED, VALUE_PATTERNS, JsonFormatter, redact_key_values

ROOT = Path(__file__).resolve().parents[2]
SECRETS = {
    "password": "hunter2-secret",
    "token": "tok-secret-123",
    "otp": "424242",
    "email": "person@example.com",
    "phone": "+919999999999",
    "muid": "person@mulearn",
}


def record(msg="hello %s", args=("world",), extra=None, exc_info=None):
    item = logging.LogRecord("tests.logger", logging.WARNING, __file__, 1, msg, args, exc_info)
    for key, value in (extra or {}).items():
        setattr(item, key, value)
    return item


def render(item):
    return JsonFormatter().format(item)


def test_a_line_has_the_standard_fields():
    token = context.request_id.set("req_abc12345")
    try:
        line = json.loads(render(record()))
    finally:
        context.request_id.reset(token)

    assert line["level"] == "WARNING"
    assert line["logger"] == "tests.logger"
    assert line["message"] == "hello world"
    assert line["request_id"] == "req_abc12345"
    assert line["user_id"] is None
    assert line["trace_id"] is None
    assert line["time"].endswith("Z")


def test_the_user_id_comes_from_the_context():
    token = context.user_id.set("user-1")
    try:
        assert json.loads(render(record()))["user_id"] == "user-1"
    finally:
        context.user_id.reset(token)


def test_sensitive_extra_keys_are_redacted():
    output = render(record(extra=SECRETS))
    line = json.loads(output)

    for key, secret in SECRETS.items():
        assert line[key] == REDACTED
        assert secret not in output


@pytest.mark.parametrize("key", ["accessToken", "refresh_token", "user_email", "phone_number", "new-password", "OTP"])
def test_variants_of_sensitive_keys_are_redacted(key):
    output = render(record(extra={key: "secret-value-xyz"}))

    assert json.loads(output)[key] == REDACTED
    assert "secret-value-xyz" not in output


def test_sensitive_keys_inside_nested_extra_data_are_redacted():
    extra = {"payload": {"user": {"email": "person@example.com", "name": "Person"}, "items": [{"otp": "424242"}]}}
    output = render(record(extra=extra))
    line = json.loads(output)

    assert line["payload"]["user"] == {"email": REDACTED, "name": "Person"}
    assert line["payload"]["items"] == [{"otp": REDACTED}]
    assert "person@example.com" not in output
    assert "424242" not in output


def test_a_dict_message_is_redacted():
    output = render(record(msg={"event": "login", "password": "hunter2-secret"}, args=()))

    assert json.loads(output)["message"] == {"event": "login", "password": REDACTED}
    assert "hunter2-secret" not in output


def test_a_nested_email_in_a_mapping_argument_is_redacted_before_formatting():
    item = record(msg="signed up %s", args=({"user": {"email": "person@example.com", "name": "Person"}},))

    output = render(item)

    assert json.loads(output)["message"] == "signed up {'user': {'email': '[redacted]', 'name': 'Person'}}"
    assert "person@example.com" not in output


def test_a_named_format_argument_is_redacted():
    item = record(msg="otp %(otp)s for %(user)s", args=({"otp": "424242", "user": {"email": "person@example.com"}},))

    output = render(item)

    assert json.loads(output)["message"] == "otp [redacted] for {'email': '[redacted]'}"
    assert "424242" not in output


def test_a_mapping_among_several_arguments_is_redacted():
    output = render(record(msg="%s sent %s", args=("job-7", {"to": {"phone": "+919999999999"}})))

    assert json.loads(output)["message"] == "job-7 sent {'to': {'phone': '[redacted]'}}"


def test_the_record_itself_is_left_unchanged():
    args = {"user": {"email": "person@example.com"}}
    item = record(msg="signed up %s", args=(args,))

    render(item)

    assert item.args == args
    assert item.getMessage() == "signed up {'user': {'email': 'person@example.com'}}"


def raised(error):
    try:
        raise error
    except type(error):
        return sys.exc_info()


def test_sensitive_values_in_exception_text_are_redacted():
    error = ValueError("bad payload {'user': {'email': 'a@b.in', 'password': 'hunter2-secret'}, 'otp': 424242}")

    output = render(record(exc_info=raised(error)))
    exception = json.loads(output)["exception"]

    assert "{'user': {'email': '[redacted]', 'password': '[redacted]'}, 'otp': [redacted]}" in exception
    assert "hunter2-secret" not in output
    assert "424242" not in output
    assert "a@b.in" not in output


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("login failed for email=person@example.com from 10.0.0.1", "email=[redacted] from 10.0.0.1"),
        ('{"accessToken": "abc.def", "status": "ok"}', '{"accessToken": "[redacted]", "status": "ok"}'),
        ("detail='password=hunter2' code=7", "detail='password=[redacted]' code=7"),
        ("refresh_token: r-123; user_id: 42", "refresh_token: [redacted]; user_id: 42"),
    ],
)
def test_sensitive_key_value_pairs_lose_their_values(text, expected):
    assert expected in redact_key_values(text)


def test_traceback_source_lines_are_kept():
    text = '  File "/app/views.py", line 3, in post\n    password = data.get("password")\nKeyError: password=x\n'

    assert redact_key_values(text) == (
        '  File "/app/views.py", line 3, in post\n    password = data.get("password")\nKeyError: password=[redacted]\n'
    )


def test_an_email_in_stack_info_is_redacted():
    item = record()
    item.stack_info = 'Stack (most recent call last):\n  File "x.py", line 1, in f\n    notify("person@example.com")'

    output = render(item)

    assert "person@example.com" not in output
    assert json.loads(output)["stack"].endswith('notify("[redacted]")')


def test_an_email_in_a_message_or_an_extra_value_is_redacted():
    output = render(record(msg="mail to %s", args=("person@example.com",), extra={"note": "cc a.b+c@example.co.in"}))
    line = json.loads(output)

    assert line["message"] == "mail to [redacted]"
    assert line["note"] == "cc [redacted]"


@pytest.mark.parametrize(
    ("kind", "matching", "not_matching"),
    [
        ("email", "a.b+c@example.co.in", "user@localhost"),
        ("mobile", "+91 98765 43210", "2026120512345"),
        ("bearer", "Authorization: Bearer abc.def-123", "sent without a bearer"),
        ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJpZCI6IjEifQ.c2ln", "eyJhbGciOiJIUzI1NiJ9"),
    ],
)
def test_each_value_pattern_matches_what_it_should_and_nothing_else(kind, matching, not_matching):
    pattern = VALUE_PATTERNS[["email", "mobile", "bearer", "jwt"].index(kind)]

    assert pattern.search(matching)
    assert not pattern.search(not_matching)


def test_ids_match_no_value_pattern():
    for text in ("3f2a9c0e7b1d4a6f8e5c2b0a9d7f1e3c", "0b5c3f5e-8a2d-4c41-9d0e-2f1a3b4c5d6e", "req_0193a1b2c3d4"):
        assert not [pattern for pattern in VALUE_PATTERNS if pattern.search(text)]


def test_the_fixed_fields_are_never_rewritten():
    token = context.user_id.set("9876543210")
    try:
        line = json.loads(render(record(msg="call 9876543210", args=())))
    finally:
        context.user_id.reset(token)

    assert line["user_id"] == "9876543210"
    assert line["message"] == "call [redacted]"


def test_other_extra_keys_are_kept():
    line = json.loads(render(record(extra={"route": "/api/v1/x", "footprint": 3, "status_code": 200})))

    assert (line["route"], line["footprint"], line["status_code"]) == ("/api/v1/x", 3, 200)


def test_an_exception_is_included():
    try:
        raise ValueError("bad input")
    except ValueError:
        line = json.loads(render(record(exc_info=sys.exc_info())))

    assert "ValueError: bad input" in line["exception"]


def test_values_that_arent_json_are_stringified():
    assert json.loads(render(record(extra={"path": Path("a/b")})))["path"] == str(Path("a/b"))


def test_log_format_defaults_to_text_so_nothing_changes():
    assert settings.LOG_FORMAT == "text"
    assert {handler["formatter"] for handler in settings.LOGGING["handlers"].values()} == {"verbose"}


def run_django(tmp_path, log_format, code):
    env = {
        **os.environ,
        "LOG_FORMAT": log_format,
        "LOGGER_DIR_PATH": str(tmp_path),
        "LOG_LEVEL": "INFO",
        "DATABASE_ENGINE": "django.db.backends.sqlite3",
        "DATABASE_NAME": ":memory:",
        "DJANGO_SETTINGS_MODULE": "mulearnbackend.settings",
    }
    script = "import django; django.setup()\n" + code
    return subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env, capture_output=True, text=True)


def test_with_log_format_json_log_lines_are_json_with_the_request_id(tmp_path):
    result = run_django(
        tmp_path,
        "json",
        "import logging\n"
        "from building_blocks.observability import context\n"
        "context.request_id.set('req_fromsubprocess')\n"
        "logging.getLogger('tests.json').warning('signed in', extra={'email': 'person@example.com'})\n",
    )

    assert result.returncode == 0, result.stderr
    lines = [json.loads(line) for line in (tmp_path / "root.log").read_text(encoding="utf-8").splitlines()]
    ours = [line for line in lines if line["logger"] == "tests.json"]
    assert ours == [ours[0]]
    assert ours[0]["request_id"] == "req_fromsubprocess"
    assert ours[0]["email"] == REDACTED
    assert "person@example.com" not in (tmp_path / "root.log").read_text(encoding="utf-8")


def test_an_unknown_log_format_stops_startup(tmp_path):
    result = run_django(tmp_path, "yaml", "")

    assert result.returncode != 0
    assert "LOG_FORMAT" in result.stderr
