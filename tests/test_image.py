"""The backend image (issue 0035): the Dockerfile, .dockerignore, the compose files, the health check
and the stdout logging the image uses.

CI's image job builds the image and checks it runs as uid 10001; these tests hold what a build
can't show: that every deployed service still runs as it did, that nothing the image keeps imports
what it leaves out, and that the one file the app reads from tests/ at run time is kept.
"""

import ast
import http.server
import importlib.util
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text()
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.pod.yml", "docker-compose.local.yml")


def stages() -> list[str]:
    """Each stage's instructions, without the comments."""
    code = "\n".join(line for line in DOCKERFILE.splitlines() if not line.lstrip().startswith("#"))
    return re.split(r"^FROM ", code + "\n", flags=re.MULTILINE)[1:]


# ── the Dockerfile ──────────────────────────────────────────────────────────


def test_two_stages_on_a_supported_base():
    builder, runtime = stages()
    assert builder.startswith("python:3.10-slim-bookworm AS builder")
    assert runtime.startswith("python:3.10-slim-bookworm\n")


def test_only_the_builder_has_compilers_and_headers():
    builder, runtime = stages()
    for package in ("build-essential", "default-libmysqlclient-dev", "pkg-config"):
        assert package in builder
        assert package not in runtime
    assert "libmariadb3" in runtime
    # The packages are installed once, hash-checked, and copied over whole.
    assert "--require-hashes -r requirements.lock" in builder
    assert "pip install" not in runtime
    assert "COPY --from=builder /opt/venv /opt/venv" in runtime


def test_it_runs_as_app_uid_10001_with_the_code_left_to_root():
    runtime = stages()[1]
    assert "--uid 10001" in runtime and "--gid 10001" in runtime
    assert runtime.count("\nUSER ") == 1
    assert "\nUSER app\n" in runtime
    # Only what the app writes is its own; COPY . . comes before USER, so the code stays root's.
    assert runtime.index("COPY . .") < runtime.index("USER app")
    assert "chown app:app /var/log/mulearnbackend /app/assets /app/media" in runtime
    assert "chown -R" not in runtime


def test_its_environment_and_command():
    runtime = stages()[1]
    for setting in ("PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", "LOG_OUTPUT=stdout"):
        assert setting in runtime
    assert 'CMD ["gunicorn", "-c", "gunicorn.conf.py", "mulearnbackend.wsgi"]' in runtime
    assert 'CMD ["python", "/app/deploy/healthcheck.py"]' in runtime
    assert (ROOT / "deploy" / "healthcheck.py").is_file()
    assert (ROOT / "gunicorn.conf.py").is_file()


def test_the_build_context_leaves_out_what_the_app_doesnt_need():
    ignored = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    for entry in (".git", "venv/", ".venv", "docs/", "tests/", "**/tests/", "**/__pycache__/", "logs/", "**/*.pyc"):
        assert entry in ignored
    # Every env file: a secret copied into an image is published with it.
    assert ".env*" in ignored


# The test tier's own pre-flight (scripts/test.sh): it never runs in the image.
TEST_TOOLING = {"scripts/check_test_mysql.py"}


def test_no_code_the_image_keeps_imports_a_tests_package():
    """.dockerignore drops every tests/ folder, so nothing outside one may import from one."""
    offenders = []
    for path in ROOT.rglob("*.py"):
        parts = path.relative_to(ROOT).parts
        if (
            "tests" in parts
            or parts[0] in {"docs", ".venv", "venv"}
            or path.name.startswith("test_")
            or path.name == "conftest.py"
        ):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            if any(name == "tests" or name.startswith("tests.") or ".tests" in name for name in names):
                offenders.append(path.relative_to(ROOT).as_posix())
    assert sorted(set(offenders)) == sorted(TEST_TOOLING)


# Code the image keeps that names a path under tests/.
NAMES_A_TESTS_PATH = {
    # Reads its allowlist the first time a command runs inside a legacy transaction.
    "building_blocks/persistence/command.py",
    # Writes a new module's empty test folders into a checkout: a developer's command.
    "building_blocks/management/commands/new_module.py",
}


def test_the_file_the_app_reads_from_tests_is_kept_in_the_image():
    """A path under tests/ in the app's code is a file the image may not have: only these name one."""
    named = set()
    for path in ROOT.rglob("*.py"):
        parts = path.relative_to(ROOT).parts
        # scripts/ is CI and maintainer tooling: it never runs in the image.
        if (
            "tests" in parts
            or parts[0] in {"docs", ".venv", "venv", "loadtest", "scripts"}
            or path.name.startswith("test_")
            or path.name == "conftest.py"
        ):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docs
                and (node.value == "tests" or node.value.startswith("tests/") or "/tests/" in node.value)
            ):
                named.add(path.relative_to(ROOT).as_posix())
    assert named == NAMES_A_TESTS_PATH

    from building_blocks.persistence import command

    kept = command.ALLOWLIST.relative_to(ROOT).as_posix()
    assert command.ALLOWLIST.is_file()
    assert f"!{kept}" in (ROOT / ".dockerignore").read_text().splitlines()


# ── the compose files ───────────────────────────────────────────────────────


def built_services():
    for name in COMPOSE_FILES:
        services = yaml.safe_load((ROOT / name).read_text())["services"]
        for service, spec in services.items():
            if "build" in spec:
                yield name, service, spec


def test_every_service_built_from_the_image_keeps_running_as_root_with_log_files():
    """Their host log, assets and media folders are root's: as app, the first log line would fail."""
    seen = list(built_services())
    assert len(seen) == 9
    for name, service, spec in seen:
        assert spec.get("user") == "root", f"{name}: {service}"
        assert spec.get("environment", {}).get("LOG_OUTPUT") == "files", f"{name}: {service}"


def test_only_the_web_servers_keep_the_health_check():
    for name, service, spec in built_services():
        command = " ".join(spec.get("entrypoint") or []) + " " + str(spec.get("command") or "")
        serves = "runserver" in command or "gunicorn" in command
        disabled = spec.get("healthcheck", {}).get("disable") is True
        assert disabled is not serves, f"{name}: {service}"


# ── the health check ────────────────────────────────────────────────────────


@pytest.fixture
def healthcheck():
    spec = importlib.util.spec_from_file_location("healthcheck", ROOT / "deploy" / "healthcheck.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("allowed", "explicit", "expected"),
    [
        ("*", "", "localhost"),
        ("api.mulearn.org,mulearn.org", "", "api.mulearn.org"),
        (" , .mulearn.org", "", "mulearn.org"),
        ("", "", "localhost"),
        ("api.mulearn.org", "internal.local", "internal.local"),
    ],
)
def test_it_sends_a_host_django_allows(healthcheck, monkeypatch, allowed, explicit, expected):
    monkeypatch.setenv("ALLOWED_HOSTS", allowed)
    monkeypatch.setenv("HEALTHCHECK_HOST", explicit)
    assert healthcheck.host() == expected


@pytest.fixture
def server(monkeypatch):
    """A local server whose /healthz/live answers each test's status, recording the Host it got."""
    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"], seen["host"] = self.path, self.headers["Host"]
            self.send_response(seen["status"])
            if seen["status"] == 301:
                self.send_header("Location", "http://127.0.0.1:9/healthz/live")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("HEALTHCHECK_PORT", str(httpd.server_address[1]))
    monkeypatch.setenv("ALLOWED_HOSTS", "api.mulearn.org")
    monkeypatch.delenv("HEALTHCHECK_HOST", raising=False)
    yield seen
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize(("status", "exit_code"), [(200, 0), (500, 1), (503, 1), (400, 1), (301, 1)])
def test_only_a_200_is_healthy_and_no_redirect_is_followed(healthcheck, server, status, exit_code):
    server["status"] = status
    assert healthcheck.main() == exit_code
    assert server["path"] == "/healthz/live"
    assert server["host"] == "api.mulearn.org"


def test_no_server_is_unhealthy(healthcheck, monkeypatch, capsys):
    # A local port nothing listens on.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv("HEALTHCHECK_PORT", str(port))

    assert healthcheck.main() == 1
    assert "ConnectionRefusedError" in capsys.readouterr().err


# ── LOG_OUTPUT ──────────────────────────────────────────────────────────────

LOG_SOME = """
import logging
import django
django.setup()
logging.getLogger("django.request").info("request line")
logging.getLogger("django").error("django error")
logging.getLogger("django").warning("django warning, below its level")
logging.getLogger("api.something").warning("app warning")
"""


def run_settings(tmp_path, script=LOG_SOME, **env):
    return subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "mulearnbackend.settings", "LOG_LEVEL": "WARNING", **env},
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_stdout_prints_each_line_once_and_needs_no_log_directory(tmp_path):
    missing = tmp_path / "not-created"
    shown = run_settings(tmp_path, LOG_OUTPUT="stdout", LOGGER_DIR_PATH=str(missing))

    assert shown.returncode == 0, shown.stderr
    lines = shown.stdout.splitlines()
    for message in ("request line", "django error", "app warning"):
        assert sum(message in line for line in lines) == 1, shown.stdout
    # Each logger keeps its level.
    assert "below its level" not in shown.stdout
    assert not missing.exists()


def test_unset_it_writes_the_log_files_as_before(tmp_path, monkeypatch):
    # Only the image sets stdout: a host or a checkout without the setting keeps its log files.
    monkeypatch.delenv("LOG_OUTPUT", raising=False)
    shown = run_settings(tmp_path, LOGGER_DIR_PATH=str(tmp_path))

    assert shown.returncode == 0, shown.stderr
    assert "app warning" in (tmp_path / "root.log").read_text()
    assert "app warning" not in shown.stdout


def test_files_writes_the_log_files_as_before(tmp_path):
    shown = run_settings(tmp_path, LOG_OUTPUT="files", LOGGER_DIR_PATH=str(tmp_path))

    assert shown.returncode == 0, shown.stderr
    assert "request line" in (tmp_path / "request.log").read_text()
    assert "django error" in (tmp_path / "error.log").read_text()
    assert "app warning" in (tmp_path / "root.log").read_text()
    assert "request line" not in shown.stdout


def test_files_still_needs_its_log_directory(tmp_path):
    shown = run_settings(tmp_path, LOG_OUTPUT="files", LOGGER_DIR_PATH=str(tmp_path / "not-created"))
    assert shown.returncode != 0


def test_with_debug_on_the_sql_goes_to_stdout_too(tmp_path):
    query = (
        "import django; django.setup()\nfrom django.db import connection\nconnection.cursor().execute('SELECT 4321')"
    )
    shown = run_settings(tmp_path, script=query, LOG_OUTPUT="stdout", LOGGER_DIR_PATH=str(tmp_path / "x"), DEBUG="True")
    assert shown.returncode == 0, shown.stderr
    assert "SELECT 4321" in shown.stdout


def test_any_other_value_is_refused(tmp_path):
    shown = run_settings(tmp_path, LOG_OUTPUT="syslog", LOGGER_DIR_PATH=str(tmp_path))
    assert shown.returncode != 0
    assert "LOG_OUTPUT" in shown.stderr
