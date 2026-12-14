import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from _pytest.outcomes import Exit

from tests.db_guard import assert_safe_test_database

ROOT = Path(__file__).resolve().parent.parent
# A shared-looking database on an unroutable address. A run that got past the guard would
# start Django, whose start-up query would hang on the TCP connect until the timeout below.
SHARED_DATABASE = {
    "DATABASE_ENGINE": "django.db.backends.mysql",
    "DATABASE_NAME": "shared_db",
    "DATABASE_HOST": "10.255.255.1",
    "DATABASE_PORT": "3306",
    "DATABASE_USER": "guard",
    "DATABASE_PASSWORD": "guard",
    "SYSTEM_ADMIN_ID": "00000000-0000-4000-8000-000000000001",
}
REFUSAL = "Refusing to run tests against database 'shared_db' on host '10.255.255.1'."
TARGET = "tests/test_system_user_id.py"
NO_CONFTEST = ["--noconftest", "--collect-only", "-p", "no:cacheprovider"]


def database(engine="django.db.backends.mysql", host="localhost", name="test_mulearn"):
    return {"ENGINE": engine, "HOST": host, "NAME": name}


def test_sqlite_is_allowed():
    assert_safe_test_database(database(engine="django.db.backends.sqlite3", host="dev.example.com", name="mulearn"))


@pytest.mark.parametrize("host", ["", "localhost", "127.0.0.1", "mysql", "db"])
def test_local_test_database_is_allowed(host):
    assert_safe_test_database(database(host=host, name="test_mulearn"))


@pytest.mark.parametrize(
    "host, name",
    [
        ("localhost", "mulearn"),
        ("dev.example.com", "test_mulearn"),
        ("", "mulearn"),
    ],
)
def test_unsafe_database_is_refused(host, name):
    with pytest.raises(Exit) as refused:
        assert_safe_test_database(database(host=host, name=name))

    assert refused.value.returncode == 2
    message = refused.value.msg
    assert f"'{name}'" in message
    assert f"'{host}'" in message
    assert "docs/architecture/12-testing-and-quality-gates.md" in message
    assert "DATABASE_ENGINE=django.db.backends.sqlite3" in message


def shared_database_env(**changes):
    env = {**os.environ, **SHARED_DATABASE, **changes}
    for name in ("DJANGO_SETTINGS_MODULE", "PYTEST_ADDOPTS"):
        env.pop(name, None)
    return env


@pytest.mark.parametrize(
    "settings_from",
    [
        (["--ds=mulearnbackend.settings"], {}),
        ([], {"DJANGO_SETTINGS_MODULE": "mulearnbackend.settings"}),
        ([], {}),
    ],
    ids=["ds-option", "environment", "default"],
)
def test_a_run_without_the_root_conftest_is_still_refused(settings_from):
    # --noconftest skips the root conftest. The guard still runs, as the -p plugin pytest.ini
    # loads, before pytest-django starts Django: so the refusal comes in seconds, not a hang.
    args, env = settings_from
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *NO_CONFTEST, *args, TARGET],
        cwd=ROOT,
        env=shared_database_env(PYTHONPATH=str(ROOT), **env),
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert REFUSAL in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "dropping_the_plugin",
    [["-o", "addopts="], ["-p", "no:tests.db_guard_plugin"]],
    ids=["override-addopts", "disable-plugin"],
)
def test_a_run_without_the_plugin_is_still_refused_by_the_root_conftest(dropping_the_plugin):
    # The root conftest checks again before django.setup(), so the refusal still comes before any
    # query: in seconds, not a hang on the unroutable host.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *dropping_the_plugin, "--collect-only", "-p", "no:cacheprovider", TARGET],
        cwd=ROOT,
        env=shared_database_env(PYTHONPATH=str(ROOT)),
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert REFUSAL in result.stderr
    assert "Traceback" not in result.stderr


def test_the_pytest_script_without_the_repository_on_the_path_stops_at_the_plugin():
    # The console script doesn't put the repository on sys.path, so the guard plugin can't be
    # imported. The run must then stop there, not go on without the guard.
    script = shutil.which("pytest", path=sysconfig.get_path("scripts"))
    if script is None:
        pytest.skip("this interpreter has no pytest console script")
    env = shared_database_env()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [script, *NO_CONFTEST, "--ds=mulearnbackend.settings", TARGET],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert 'Error importing plugin "tests.db_guard_plugin"' in result.stdout + result.stderr
