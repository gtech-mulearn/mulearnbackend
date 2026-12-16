"""Run the test-database guard before Django starts, whatever else the run skips.

pytest.ini loads this module with ``addopts = -p tests.db_guard_plugin``, so it runs even
with ``--noconftest``. Its hook wraps ``pytest_load_initial_conftests``, which runs before any
conftest is loaded and before pytest-django calls ``django.setup()``: ``DbConfig.ready()``
queries the database, so a guard that ran any later would come after a query.

It also turns telemetry off for the run (issue 0043).

``-p no:tests.db_guard_plugin`` turns it off; the runners and CI never pass it.
See docs/architecture/12-testing-and-quality-gates.md.
"""

import importlib
import os
import sys

import pytest

from tests.db_guard import assert_safe_test_database

SETTINGS_ENV = "DJANGO_SETTINGS_MODULE"
# The root conftest's default when nothing names a settings module.
DEFAULT_SETTINGS = "mulearnbackend.settings"
TELEMETRY_OFF = {"OTEL_ENABLED": "false", "SENTRY_DSN": ""}


def settings_module_name(early_config, parser, args) -> str:
    """The settings module pytest-django will use: --ds, then the environment, then the ini file."""
    options = parser.parse_known_args(args)
    if getattr(options, "ds", None):
        return options.ds
    if os.environ.get(SETTINGS_ENV):
        return os.environ[SETTINGS_ENV]
    try:
        from_ini = early_config.getini(SETTINGS_ENV)
    except ValueError:  # pytest-django isn't installed, so the ini key isn't declared
        from_ini = ""
    return from_ini or DEFAULT_SETTINGS


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config, parser, args):
    # Telemetry stays off in a test run, however it was started and whatever .env says: a test that
    # imports wsgi.py or sends worker_init would otherwise report to a real Sentry (issue 0043).
    # test_telemetry.py turns it on in a process of its own. Set before the settings are read.
    os.environ.update(TELEMETRY_OFF)
    # Importing the settings runs typed configuration but no app's ready(), so nothing connects.
    settings = importlib.import_module(settings_module_name(early_config, parser, args))
    try:
        assert_safe_test_database(settings.DATABASES["default"])
    except pytest.exit.Exception as refused:
        # pytest.exit raised from this hook ends with a traceback and exit code 1.
        print(refused.msg, file=sys.stderr)
        raise SystemExit(refused.returncode) from None
    yield
