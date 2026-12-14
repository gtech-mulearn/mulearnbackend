"""Fitness function: outbound HTTP clients are declared in one place (issue 0022, ADR-006, ADR-048).

A client's HTTP_<NAME>_* settings are typed configuration. settings.py imports
mulearnbackend/http_clients.py before config.raise_if_invalid(), so a bad value stops startup
instead of failing on the client's first use, inside a request. A declare_client call anywhere
else in production code would be checked only once its module happened to be imported. The scan
reads the source with ast and imports nothing.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

REGISTRY = "mulearnbackend/http_clients.py"
# building_blocks/http.py defines declare_client, and its docstring shows a call.
NOT_CHECKED = {REGISTRY, "building_blocks/http.py"}
# Tooling directories that aren't the repository's code. Hidden directories (.git, .venv) are skipped too.
NOT_SCANNED = {"__pycache__", "node_modules", "venv", "env", "site-packages", "logs"}
RULE = f"declare clients only in {REGISTRY}, which settings.py imports before checking the configuration"


def calls_declare_client(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    function = node.func
    return (isinstance(function, ast.Name) and function.id == "declare_client") or (
        isinstance(function, ast.Attribute) and function.attr == "declare_client"
    )


def stray_declarations(root: Path) -> list[str]:
    """One `path:line: rule` line per declare_client call outside the registry and tests/ directories."""
    found = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(
            d for d in subdirectories if not d.startswith(".") and d not in NOT_SCANNED and d != "tests"
        )
        for name in sorted(files):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if not name.endswith(".py") or relative in NOT_CHECKED:
                continue
            # utf-8-sig: a file saved with a byte-order mark (some Windows editors add one) still parses.
            source = path.read_text(encoding="utf-8-sig")
            if "declare_client" not in source:
                continue
            for node in ast.walk(ast.parse(source, filename=relative)):
                if calls_declare_client(node):
                    found.append(f"{relative}:{node.lineno}: {RULE}")
    return sorted(found)


def test_clients_are_declared_only_in_the_registry():
    found = stray_declarations(ROOT)

    assert not found, "\n".join(found)


def test_a_declaration_outside_the_registry_is_found(tmp_path):
    (tmp_path / "modules/events").mkdir(parents=True)
    (tmp_path / "modules/events/partners.py").write_text(
        "from building_blocks import http\n\n\nhttp.declare_client('ticketing')\n"
    )
    (tmp_path / "utils").mkdir()
    (tmp_path / "utils/sso.py").write_text("from building_blocks.http import declare_client\ndeclare_client('sso')\n")

    assert stray_declarations(tmp_path) == [
        f"modules/events/partners.py:4: {RULE}",
        f"utils/sso.py:2: {RULE}",
    ]


def test_the_registry_tests_and_tooling_are_not_flagged(tmp_path):
    call = "from building_blocks.http import declare_client\ndeclare_client('partner')\n"
    for relative in (
        REGISTRY,
        "building_blocks/http.py",
        "building_blocks/tests/test_http.py",
        "modules/events/tests/test_partners.py",
        ".venv/lib/partner.py",
        "node_modules/x/partner.py",
    ):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(call)
    (tmp_path / "modules/events/notes.py").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "modules/events/notes.py").write_text('"""Call declare_client(...) in the registry."""\n')

    assert stray_declarations(tmp_path) == []


# Puts a stand-in registry first on mulearnbackend's package path, then imports the settings.
STARTUP_PROBE = """
import sys

import mulearnbackend

mulearnbackend.__path__.insert(0, sys.argv[1])
from django.core.exceptions import ImproperlyConfigured

try:
    import mulearnbackend.settings
except ImproperlyConfigured as error:
    print(error)
    sys.exit(3)
"""


def test_a_bad_client_setting_stops_startup(tmp_path):
    (tmp_path / "http_clients.py").write_text(
        "from building_blocks.http import declare_client\n\ndeclare_client('probe')\n"
    )
    env = {**os.environ, "HTTP_PROBE_READ_TIMEOUT": "0"}

    result = subprocess.run(
        [sys.executable, "-c", STARTUP_PROBE, str(tmp_path)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 3, result.stdout + result.stderr
    assert "HTTP_PROBE_READ_TIMEOUT" in result.stdout
