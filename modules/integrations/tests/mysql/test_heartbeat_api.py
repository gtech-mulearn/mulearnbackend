"""The heartbeat endpoint with a real service client and secret, as the bot will call it (issue 0101)."""

import uuid

import pytest
from django.conf import settings

from building_blocks.auth import service_clients
from modules.integrations import public

pytestmark = [pytest.mark.mysql, pytest.mark.django_db, pytest.mark.usefixtures("memory_caches")]

PATH = "/api/v1/internal/integrations/heartbeat/"
BODY = {"processed": 3, "channelActivity": 8, "windowSeconds": 60}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(service_clients, "_local", service_clients._LocalWindows())
    monkeypatch.setattr(service_clients, "_remembered", service_clients._Remembered())


def issued(*scopes):
    name = f"probe-{uuid.uuid4().hex[:12]}"
    return service_clients.create_client(
        name, scopes=scopes, quota_per_minute=600, operator=settings.SYSTEM_ADMIN_ID, reason="Heartbeat probe"
    )


def test_the_bot_s_client_reports_a_heartbeat(client):
    bot = issued("contributions.write", "integrations.heartbeat")

    response = client.post(
        PATH, BODY, content_type="application/json", HTTP_AUTHORIZATION=f"Service {bot.name}:{bot.secret}"
    )

    assert response.status_code == 200, response.content
    assert public.last_heartbeat(bot.name).processed == 3


def test_a_client_without_the_scope_gets_403(client):
    other = issued("contributions.write")

    response = client.post(
        PATH, BODY, content_type="application/json", HTTP_AUTHORIZATION=f"Service {other.name}:{other.secret}"
    )

    assert response.status_code == 403
    assert public.last_heartbeat(other.name) is None


def test_a_member_s_token_gets_401(client):
    response = client.post(PATH, BODY, content_type="application/json", HTTP_AUTHORIZATION="Bearer probe-not-a-token")

    assert response.status_code == 401
