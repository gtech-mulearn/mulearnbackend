"""Fitness function: no Django migrations anywhere (issue 0024, ADR-014, ADR-016).

The schema comes from db-scripts, never from Django migrations. A `migrations` directory holding any
Python file fails, whether or not git tracks it (.gitignore hides migration files, so a local
makemigrations run would otherwise go unseen). The scan reads the file tree and imports nothing.
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The deprecated launchpad app is the one exception the issue allows.
ALLOWED = ("api/launchpad/",)
# Tooling directories that aren't the repository's code. Hidden directories (.git, .venv) are skipped too.
NOT_SCANNED = {"__pycache__", "node_modules", "venv", "env", "site-packages", "logs"}
RULE = (
    "no Django migrations: the schema comes from db-scripts (an alter plus the managed=False model), "
    "never from a migrations package (docs/architecture/04-module-rules.md, ADR-014)"
)


def migration_packages(root: Path) -> list[str]:
    """One `path:1: rule (files)` line per migrations directory that holds Python files.

    The path is the directory's `__init__.py`, or its first Python file when it has none, in the
    `path:line: rule` form the other fitness tests use, so an editor or CI log links to it.
    """
    found = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(d for d in subdirectories if not d.startswith(".") and d not in NOT_SCANNED)
        path = Path(directory)
        relative = path.relative_to(root).as_posix()
        if path.name != "migrations" or (relative + "/").startswith(ALLOWED):
            continue
        sources = sorted(f"{relative}/{name}" for name in files if name.endswith(".py"))
        if sources:
            init = f"{relative}/__init__.py"
            first = init if init in sources else sources[0]
            found.append(f"{first}:1: {RULE} ({', '.join(sources)})")
    return sorted(found)


def test_there_are_no_migrations():
    found = migration_packages(ROOT)

    assert not found, "\n".join(found)


def test_a_migrations_package_is_found(tmp_path):
    for package in ("modules/events/migrations", "api/dashboard/user/migrations"):
        (tmp_path / package).mkdir(parents=True)
        (tmp_path / package / "__init__.py").touch()
    (tmp_path / "modules/events/migrations/0001_initial.py").touch()

    found = migration_packages(tmp_path)

    assert [line.split(": ")[0] for line in found] == [
        "api/dashboard/user/migrations/__init__.py:1",
        "modules/events/migrations/__init__.py:1",
    ]
    assert "modules/events/migrations/0001_initial.py" in found[1]
    assert "schema comes from db-scripts" in found[1]


def test_a_migrations_directory_without_an_init_is_found(tmp_path):
    (tmp_path / "db/migrations").mkdir(parents=True)
    (tmp_path / "db/migrations/0002_more.py").touch()
    (tmp_path / "db/migrations/0001_initial.py").touch()

    assert [line.split(": ")[0] for line in migration_packages(tmp_path)] == ["db/migrations/0001_initial.py:1"]


def test_launchpad_and_tooling_directories_are_not_scanned(tmp_path):
    for package in (
        "api/launchpad/migrations",
        ".venv/lib/django/contrib/auth/migrations",
        "node_modules/x/migrations",
    ):
        (tmp_path / package).mkdir(parents=True)
        (tmp_path / package / "__init__.py").touch()
    (tmp_path / "modules/events/migrations/__pycache__").mkdir(parents=True)

    assert migration_packages(tmp_path) == []
