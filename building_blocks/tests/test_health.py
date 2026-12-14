"""/healthz/live, /healthz/ready and /healthz/deps (issue 0032, ADR-040).

ready is process-local: only draining fails it, never a shared dependency, so one bad
dependency can't take every node out of the load balancer. /healthz/deps reports the
dependencies to operators who send the token. These tests use the real CACHES setting.
"""

import logging

import MySQLdb
import pytest
from django.core.management import get_commands
from django.db import OperationalError, connection
from django.db.backends.mysql.base import DatabaseWrapper as MySQLWrapper
from django.test import Client

from building_blocks.health import views

TOKEN = "deps-token-for-tests"
MYSQL_SETTINGS = {
    "NAME": "test_mulearn",
    "USER": "health",
    "PASSWORD": "health",
    "HOST": "127.0.0.1",
    # A string, as DATABASE_PORT is in settings: the probe must get Django's int.
    "PORT": "3306",
    "OPTIONS": {},
}


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def no_drain(tmp_path, settings):
    settings.DRAIN_FLAG_PATH = str(tmp_path / "mulearn-drain")
    return tmp_path / "mulearn-drain"


class FakeRedis:
    def __init__(self, broken):
        self.broken = broken

    def ping(self):
        if self.broken:
            raise ConnectionError("redis unreachable")
        return True


class FakeMySQL:
    def __init__(self):
        self.calls = []

    def __call__(self, **params):
        self.calls.append(params)
        return self

    def cursor(self):
        return self

    def execute(self, sql):
        self.calls.append(sql)

    def close(self):
        pass


@pytest.fixture
def dependencies(monkeypatch):
    """Every dependency answers, until a test breaks one: mysql, redis_state or redis_cache."""
    mysql = FakeMySQL()
    broken = set()

    def connect(**params):
        if "mysql" in broken:
            raise MySQLdb.OperationalError(2003, "Can't connect to MySQL server")
        return mysql(**params)

    def redis(alias):
        return FakeRedis({"state": "redis_state", "default": "redis_cache"}[alias] in broken)

    monkeypatch.setattr(views, "connections", {"default": MySQLWrapper(MYSQL_SETTINGS)})
    monkeypatch.setattr(MySQLdb, "connect", connect)
    monkeypatch.setattr(views, "get_redis_connection", redis)
    mysql.broken = broken
    return mysql


@pytest.fixture
def token(settings):
    settings.HEALTH_DEPS_TOKEN = TOKEN
    return {"HTTP_X_HEALTH_TOKEN": TOKEN}


def test_live_is_always_200(client):
    response = client.get("/healthz/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_live_is_200_even_while_draining(client, no_drain):
    no_drain.touch()

    assert client.get("/healthz/live").status_code == 200


def test_ready_is_200_when_not_draining(client, no_drain):
    response = client.get("/healthz/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_touching_the_drain_file_makes_ready_503_on_the_next_request(client, no_drain):
    assert client.get("/healthz/ready").status_code == 200

    no_drain.touch()
    response = client.get("/healthz/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "draining"}

    no_drain.unlink()
    assert client.get("/healthz/ready").status_code == 200


def test_ready_stays_200_while_the_database_fails(client, no_drain, monkeypatch):
    def broken():
        raise OperationalError("database unreachable")

    monkeypatch.setattr(connection, "cursor", broken)

    assert client.get("/healthz/ready").status_code == 200


def test_ready_stays_200_while_redis_fails(client, no_drain, monkeypatch):
    monkeypatch.setattr("django_redis.get_redis_connection", lambda alias="default": FakeRedis(broken=True))
    monkeypatch.setattr(views, "get_redis_connection", lambda alias="default": FakeRedis(broken=True))

    assert client.get("/healthz/ready").status_code == 200


def test_the_drain_flag_defaults_to_tmp():
    from building_blocks.health.drain import DEFAULT_DRAIN_FLAG_PATH

    assert DEFAULT_DRAIN_FLAG_PATH == "/tmp/mulearn-drain"


@pytest.mark.parametrize("path", ["/healthz/live", "/healthz/ready", "/healthz/deps"])
def test_writes_are_refused(client, path):
    assert client.post(path).status_code == 405


@pytest.mark.parametrize("path", ["/healthz/live", "/healthz/ready"])
def test_no_token_is_needed_and_head_works(client, path, no_drain):
    assert client.head(path).status_code == 200


# --- /healthz/deps ------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "   "], ids=["unset", "empty", "blank"])
def test_deps_is_404_while_no_token_is_configured(client, dependencies, settings, value):
    settings.HEALTH_DEPS_TOKEN = value

    assert client.get("/healthz/deps", HTTP_X_HEALTH_TOKEN=value or "").status_code == 404
    assert dependencies.calls == []


@pytest.mark.parametrize("header", [{}, {"HTTP_X_HEALTH_TOKEN": ""}, {"HTTP_X_HEALTH_TOKEN": "wrong"}])
def test_deps_is_403_without_the_right_token(client, dependencies, token, header):
    response = client.get("/healthz/deps", **header)

    assert response.status_code == 403
    assert response.json() == {"status": "forbidden"}
    assert dependencies.calls == []


def test_deps_is_200_when_every_dependency_answers(client, dependencies, token):
    response = client.get("/healthz/deps", **token)

    assert response.status_code == 200
    assert response.json() == {"mysql": "ok", "redis_state": "ok", "redis_cache": "ok"}
    params, sql = dependencies.calls
    assert params["port"] == 3306
    assert (params["host"], params["database"]) == ("127.0.0.1", "test_mulearn")
    assert (params["connect_timeout"], params["read_timeout"]) == (2, 2)
    assert sql == "SELECT 1"


@pytest.mark.parametrize("down", ["mysql", "redis_state", "redis_cache"])
def test_deps_is_503_and_names_the_dependency_that_fails(client, dependencies, token, down):
    dependencies.broken.add(down)

    response = client.get("/healthz/deps", **token)

    assert response.status_code == 503
    assert response.json() == {
        name: "down" if name == down else "ok" for name in ("mysql", "redis_state", "redis_cache")
    }


def test_a_failed_probe_is_logged_without_its_message(client, dependencies, token, caplog):
    dependencies.broken.add("mysql")

    with caplog.at_level(logging.WARNING, logger="building_blocks.health.views"):
        client.get("/healthz/deps", **token)

    probes = [record.getMessage() for record in caplog.records if record.name == "building_blocks.health.views"]
    assert probes == ["/healthz/deps: mysql is down (OperationalError)"]


def test_runserver_doesnt_log_successful_checks():
    # manage.py runserver is Daphne's, which logs each request to django.channels.server:
    # 2xx at INFO, 5xx at ERROR. The project's LOGGING keeps that logger at the django
    # logger's ERROR level. (Production's daphne CLI writes its own access log to stdout,
    # which no logging setting filters; issue 0033 replaces it with gunicorn.)
    assert get_commands()["runserver"] == "daphne"

    access_log = logging.getLogger("django.channels.server")
    assert not access_log.isEnabledFor(logging.INFO)
    assert access_log.isEnabledFor(logging.ERROR)
