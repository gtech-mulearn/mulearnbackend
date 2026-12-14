"""/healthz/deps against the MySQL tier's database: Django's connection parameters work with MySQLdb.connect.

The probe opens a connection of its own, so the test needs no django_db access. Redis isn't part of
this tier, so its probes are stubbed.
"""

import pytest
from django.db import connections
from django.test import Client

from building_blocks.health import views

pytestmark = pytest.mark.mysql


class Answers:
    def ping(self):
        return True


@pytest.fixture
def token(settings, monkeypatch):
    settings.HEALTH_DEPS_TOKEN = "mysql-tier-token"
    monkeypatch.setattr(views, "get_redis_connection", lambda alias: Answers())
    return {"HTTP_X_HEALTH_TOKEN": "mysql-tier-token"}


def test_the_mysql_probe_reaches_the_database(token):
    response = Client().get("/healthz/deps", **token)

    assert response.status_code == 200
    assert response.json() == {"mysql": "ok", "redis_state": "ok", "redis_cache": "ok"}


def test_the_mysql_probe_reports_a_database_it_cant_reach(token, monkeypatch):
    # Port 1 on the same host refuses at once, without a login attempt.
    monkeypatch.setitem(connections["default"].settings_dict, "PORT", "1")

    response = Client().get("/healthz/deps", **token)

    assert response.status_code == 503
    assert response.json() == {"mysql": "down", "redis_state": "ok", "redis_cache": "ok"}
