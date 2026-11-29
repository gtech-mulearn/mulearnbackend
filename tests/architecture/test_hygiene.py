"""Fitness function: no print() and no silently swallowed exceptions in new code (issue 0024, ADR-016).

Scans building_blocks/ and modules/ with ast; it never imports the code it checks. Legacy code is
out of scope: these rules apply to new code only (docs/architecture/04-module-rules.md).
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SCANNED = ("building_blocks", "modules")
BROAD = {"Exception", "BaseException"}
PRINT_RULE = "print() call: log through the logging module instead (docs/architecture/04-module-rules.md)"
SWALLOW_RULE = (
    "an except that swallows every exception and does nothing: catch the exceptions you expect, "
    "or log and re-raise (docs/architecture/04-module-rules.md)"
)


def is_broad(handler: ast.ExceptHandler) -> bool:
    """A bare except, or one that catches Exception or BaseException (alone or in a tuple)."""
    if handler.type is None:
        return True
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(node, ast.Name) and node.id in BROAD for node in caught)


def does_nothing(body: list[ast.stmt]) -> bool:
    """Only `pass` or `...`."""
    return all(
        isinstance(statement, ast.Pass)
        or (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and statement.value.value is ...
        )
        for statement in body
    )


def file_violations(path: Path, relative: str) -> list[tuple[int, str]]:
    # utf-8-sig: a file saved with a byte-order mark (some Windows editors add one) still parses.
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            found.append((node.lineno, PRINT_RULE))
        elif isinstance(node, ast.ExceptHandler) and is_broad(node) and does_nothing(node.body):
            found.append((node.lineno, SWALLOW_RULE))
    return found


def hygiene_violations(root: Path) -> list[str]:
    """One "path:line: rule" line per violation under building_blocks/ and modules/."""
    found = []
    for top in SCANNED:
        for path in sorted((root / top).rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            if "__pycache__" in path.parts:
                continue
            found += [f"{relative}:{line}: {rule}" for line, rule in sorted(file_violations(path, relative))]
    return found


def test_new_code_is_clean():
    found = hygiene_violations(ROOT)

    assert not found, "\n".join(found)


def write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_a_print_call_is_found(tmp_path):
    write(tmp_path, "modules/events/services/publish.py", 'def publish():\n    print("published")\n')

    found = hygiene_violations(tmp_path)

    assert len(found) == 1
    assert found[0].startswith("modules/events/services/publish.py:2: print()")


def test_swallowed_exceptions_are_found(tmp_path):
    source = (
        "try:\n    a()\nexcept Exception:\n    pass\n"
        "try:\n    a()\nexcept:\n    pass\n"
        "try:\n    a()\nexcept (ValueError, BaseException) as error:\n    ...\n"
    )
    write(tmp_path, "building_blocks/clock.py", source)

    found = hygiene_violations(tmp_path)

    assert [line.split(": ")[0] for line in found] == [
        "building_blocks/clock.py:3",
        "building_blocks/clock.py:7",
        "building_blocks/clock.py:11",
    ]
    assert all("swallows every exception" in line for line in found)


def test_handled_or_narrow_exceptions_and_print_mentions_pass(tmp_path):
    source = (
        "import logging\n"
        "try:\n    a()\nexcept KeyError:\n    pass\n"
        "try:\n    a()\nexcept Exception:\n    logging.exception('failed')\n"
        "self.stdout.write('print(x)')\n"
        "printer.print('x')\n"
    )
    write(tmp_path, "modules/events/services/ok.py", source)

    assert hygiene_violations(tmp_path) == []


def test_only_new_code_is_scanned(tmp_path):
    write(tmp_path, "api/dashboard/views.py", 'print("legacy")\n')
    write(tmp_path, "scripts/tool.py", 'print("a script")\n')

    assert hygiene_violations(tmp_path) == []


def test_a_file_saved_with_a_byte_order_mark_is_still_scanned(tmp_path):
    write(tmp_path, "building_blocks/bom.py", "\ufeffdef f():\n    print('x')\n")

    assert len(hygiene_violations(tmp_path)) == 1
