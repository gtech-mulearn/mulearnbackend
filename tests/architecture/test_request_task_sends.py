"""Fitness function: request code sends Celery tasks with safe_enqueue, or send_on_commit for
arguments that must not be stored, never with .delay() or .apply_async() (issue 0070, ADR-041).

Scans api/ and utils/ with ast, their tests excluded; it never imports the code it checks.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SCANNED = ("api", "utils")
DIRECT = {"delay", "apply_async"}
RULE = (
    "a task sent directly: use building_blocks.tasks.safe_enqueue, or send_on_commit for arguments "
    "that must not be stored (docs/architecture/modules/building_blocks.md)"
)


def is_test(relative: Path) -> bool:
    return "tests" in relative.parts or relative.name.startswith("test_") or relative.name == "conftest.py"


def direct_sends(root: Path) -> list[str]:
    """One "path:line: .name(): rule" line per .delay(...) or .apply_async(...) call."""
    found = []
    for top in SCANNED:
        for path in sorted((root / top).rglob("*.py")):
            relative = path.relative_to(root)
            if "__pycache__" in path.parts or is_test(relative):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative.as_posix())
            calls = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in DIRECT
            ]
            for call in sorted(calls, key=lambda node: node.lineno):
                found.append(f"{relative.as_posix()}:{call.lineno}: .{call.func.attr}(): {RULE}")
    return found


def test_request_code_sends_no_task_directly():
    found = direct_sends(ROOT)

    assert not found, "\n".join(found)


def write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_a_direct_send_is_found_and_tests_are_skipped(tmp_path):
    write(tmp_path, "api/things/views.py", "task.delay(1)\nx = 2\nother.apply_async(args=[1])\n")
    write(tmp_path, "utils/helpers.py", "from mu_celery import task\ntask.send_mail.delay('a')\n")
    write(tmp_path, "api/things/tests/test_views.py", "task.delay(1)\n")
    write(tmp_path, "utils/test_helpers.py", "task.apply_async()\n")

    found = [line.split(": a task")[0] for line in direct_sends(tmp_path)]

    assert found == [
        "api/things/views.py:1: .delay()",
        "api/things/views.py:3: .apply_async()",
        "utils/helpers.py:2: .delay()",
    ]


def test_safe_enqueue_and_mentions_pass(tmp_path):
    source = (
        "from building_blocks.tasks import safe_enqueue\n"
        "safe_enqueue(task, 1)\n"
        "# task.delay(1) in a comment\n"
        "text = 'call .delay() here'\n"
        "timer.delay\n"
    )
    write(tmp_path, "api/things/views.py", source)
    (tmp_path / "utils").mkdir()

    assert direct_sends(tmp_path) == []
