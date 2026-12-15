"""Persistent connections are configurable, and an ASGI server never keeps one (issue 0046).

The connections themselves are reused, health-checked and closed on MySQL:
building_blocks/tests/mysql/test_persistent_connections.py.
"""

import logging
import os
import subprocess
import sys

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.utils import ConnectionHandler

from building_blocks import config, db_connections


@pytest.fixture(autouse=True)
def fresh_guard(monkeypatch):
    """Each test starts in a process no ASGI server has started in, and leaves it that way."""
    monkeypatch.setattr(db_connections, "_under_asgi", False)
    monkeypatch.setattr(db_connections, "_reported", set())


# ── configuration ───────────────────────────────────────────────────────────


def test_unset_it_closes_every_connection_after_its_request_as_before():
    assert config.value("CONN_MAX_AGE", source=lambda name: None) == 0
    assert settings.DATABASES["default"]["CONN_MAX_AGE"] == 0


def test_the_environment_sets_it_for_the_default_database():
    # settings.py read once per process: a fresh one with CONN_MAX_AGE=60, on the tests' own database settings.
    shown = subprocess.run(
        [
            sys.executable,
            "-c",
            "from django.conf import settings; print(settings.DATABASES['default']['CONN_MAX_AGE'])",
        ],
        env={**os.environ, "CONN_MAX_AGE": "60", "DJANGO_SETTINGS_MODULE": "mulearnbackend.settings"},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    assert shown.stdout.strip() == "60"


def test_health_checks_are_on():
    assert settings.DATABASES["default"]["CONN_HEALTH_CHECKS"] is True


def test_it_takes_seconds_and_refuses_anything_else():
    assert config.value("CONN_MAX_AGE", source=lambda name: "60") == 60
    for raw in ("-1", "sixty", "60s"):
        with pytest.raises(config.ConfigError, match="CONN_MAX_AGE"):
            config.value("CONN_MAX_AGE", source=lambda name, raw=raw: raw)


# ── the guard at start-up ───────────────────────────────────────────────────


@pytest.mark.parametrize("max_age", [60, 1, None], ids=["60", "1", "forever"])
def test_an_asgi_server_refuses_to_start_with_kept_connections(max_age):
    databases = {"default": {"CONN_MAX_AGE": 0}, "replica": {"CONN_MAX_AGE": max_age}}

    with pytest.raises(ImproperlyConfigured, match=rf"\(replica has CONN_MAX_AGE={max_age!r}\)"):
        db_connections.refuse_persistent_connections_under_asgi(databases)

    assert db_connections._under_asgi is False


def test_a_database_without_the_key_closes_its_connections():
    # Django fills in CONN_MAX_AGE=0 when it first opens a connection; before that the key can be missing.
    db_connections.refuse_persistent_connections_under_asgi({"default": {}})

    assert db_connections._under_asgi is True


def test_mulearnbackends_asgi_module_runs_the_guard(monkeypatch):
    # The real entry point daphne, uvicorn and runserver load (ASGI_APPLICATION).
    monkeypatch.setitem(settings.DATABASES["default"], "CONN_MAX_AGE", 60)
    monkeypatch.delitem(sys.modules, "mulearnbackend.asgi", raising=False)

    with pytest.raises(ImproperlyConfigured, match="default has CONN_MAX_AGE=60"):
        __import__("mulearnbackend.asgi")

    monkeypatch.delitem(sys.modules, "mulearnbackend.asgi", raising=False)


def test_the_wsgi_module_doesnt(monkeypatch):
    # gunicorn serves mulearnbackend.wsgi, where kept connections are the point.
    monkeypatch.setitem(settings.DATABASES["default"], "CONN_MAX_AGE", 60)
    monkeypatch.delitem(sys.modules, "mulearnbackend.wsgi", raising=False)

    __import__("mulearnbackend.wsgi")

    assert db_connections._under_asgi is False


# ── after start-up ──────────────────────────────────────────────────────────


@pytest.fixture
def probe(tmp_path, django_db_blocker):
    """Open a real SQLite connection with the given CONN_MAX_AGE, as Django opens one for a request."""
    handlers = []

    def open_with(max_age):
        handler = ConnectionHandler(
            # A handler of its own, apart from the tests' database; Django requires a "default".
            {
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": str(tmp_path / f"{len(handlers)}.db"),
                    "CONN_MAX_AGE": max_age,
                }
            }
        )
        handlers.append(handler)
        handler["default"].ensure_connection()
        return handler["default"]

    # Only these handlers' connections are used while it's unblocked.
    with django_db_blocker.unblock():
        yield open_with
        for handler in handlers:
            handler.close_all()


def ends_with_its_request(connection):
    """close_old_connections() at the end of a request closes it."""
    connection.close_if_unusable_or_obsolete()
    return connection.connection is None


def test_after_an_asgi_start_every_new_connection_closes_at_the_end_of_its_request(probe):
    db_connections.refuse_persistent_connections_under_asgi({"default": {"CONN_MAX_AGE": 0}})

    assert ends_with_its_request(probe(0))


@pytest.mark.parametrize("max_age", [60, None], ids=["60", "forever"])
def test_a_value_changed_after_an_asgi_start_is_overruled_and_logged_once(probe, caplog, max_age):
    db_connections.refuse_persistent_connections_under_asgi({"default": {"CONN_MAX_AGE": 0}})
    caplog.set_level(logging.ERROR, logger="building_blocks.db_connections")

    first, second = probe(max_age), probe(max_age)

    assert ends_with_its_request(first) and ends_with_its_request(second)
    assert [r.getMessage() for r in caplog.records] == [
        f"CONN_MAX_AGE of database default was changed to {max_age!r} after an ASGI server started; "
        "its connections still close at the end of each request"
    ]


def test_without_an_asgi_start_a_kept_connection_outlives_its_request(probe):
    assert not ends_with_its_request(probe(60))
