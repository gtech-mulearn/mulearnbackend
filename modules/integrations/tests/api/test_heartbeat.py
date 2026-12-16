"""POST /api/v1/internal/integrations/heartbeat/ (issue 0101): who may call it and what it keeps.

The client is signed in with force_authenticate, so the scope check (RequireService) is the real one;
tests/mysql/test_heartbeat_api.py signs in with a real secret.
"""

import json
import time
from types import SimpleNamespace

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from building_blocks.api.service_authentication import ServiceUser
from building_blocks.auth import service_clients
from modules.integrations import public
from modules.integrations.api import internal_views
from modules.integrations.api.serializers import HeartbeatResponse, heartbeat_body
from modules.integrations.services import heartbeat as service
from modules.integrations.services.heartbeat import record_heartbeat

pytestmark = pytest.mark.usefixtures("memory_caches")

PATH = "/api/v1/internal/integrations/heartbeat/"
BODY = {"processed": 5, "channelActivity": 9, "windowSeconds": 60}
factory = APIRequestFactory()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(service_clients, "_local", service_clients._LocalWindows())
    monkeypatch.setattr(service_clients, "_remembered", service_clients._Remembered())
    monkeypatch.setattr(service_clients, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic))


def a_client(*scopes, name="discord-bot"):
    return ServiceUser(
        client_id="00000000-0000-4000-8000-0000000000aa",
        name=name,
        scopes=frozenset(scopes),
        act_as=frozenset(),
        quota_per_minute=600,
    )


def post(body, user=None, **headers):
    request = factory.post(PATH, data=json.dumps(body), content_type="application/json", **headers)
    if user is not None:
        force_authenticate(request, user=user)
    response = internal_views.HeartbeatView.as_view()(request)
    response.render()
    return response.status_code, json.loads(response.content)


def test_the_route_is_the_heartbeat_view():
    assert resolve(PATH).func.view_class is internal_views.HeartbeatView
    assert internal_views.HeartbeatView.required_scope == "integrations.heartbeat"


def test_a_client_with_the_scope_reports_its_heartbeat(counted):
    status, body = post(BODY, a_client("integrations.heartbeat"))

    assert status == 200
    answer = body["response"]
    assert {key: answer[key] for key in BODY} == BODY
    assert answer["client"] == "discord-bot"
    beat = public.last_heartbeat("discord-bot")
    assert (beat.processed, beat.channel_activity, beat.window_seconds) == (5, 9, 60)
    assert [name for name, _, _ in counted] == ["bot_heartbeats", "bot_events_processed", "bot_channel_activity"]


def test_it_is_kept_under_the_signed_in_client_s_name():
    post(BODY, a_client("integrations.heartbeat", name="moderation-bot"))

    assert public.last_heartbeat("moderation-bot") is not None
    assert public.last_heartbeat("discord-bot") is None


def test_a_client_without_the_scope_is_refused(counted):
    status, _ = post(BODY, a_client("contributions.write"))

    assert status == 403
    assert public.last_heartbeat("discord-bot") is None
    assert counted == []


def test_a_caller_that_isn_t_a_client_is_refused():
    status, _ = post(BODY)

    assert status == 401
    assert public.last_heartbeat("discord-bot") is None


@pytest.mark.parametrize(
    "change",
    [
        {"processed": -1},
        {"channelActivity": -1},
        {"processed": 1_000_001},
        {"windowSeconds": 0},
        {"windowSeconds": 3601},
        {"processed": "many"},
        {"processed": None},
    ],
)
def test_a_count_or_window_out_of_range_is_refused(counted, change):
    status, body = post({**BODY, **change}, a_client("integrations.heartbeat"))

    assert status == 400
    assert body["hasError"] is True
    assert public.last_heartbeat("discord-bot") is None
    assert counted == []


@pytest.mark.parametrize("missing", sorted(BODY))
def test_every_field_is_needed(missing):
    status, _ = post({key: value for key, value in BODY.items() if key != missing}, a_client("integrations.heartbeat"))

    assert status == 400


def test_an_unknown_key_is_ignored():
    status, _ = post({**BODY, "uptime": 12}, a_client("integrations.heartbeat"))

    assert status == 200


def test_the_documented_answer_has_the_keys_the_view_sends():
    beat = record_heartbeat("discord-bot", 1, 2, 60, dry_run=True)

    assert set(HeartbeatResponse().fields) == set(heartbeat_body(beat))


@pytest.mark.django_db
def test_a_dry_run_is_answered_but_records_nothing(counted):
    status, body = post(BODY, a_client("integrations.heartbeat"), HTTP_X_DRY_RUN="true")

    assert status == 200
    assert body["response"]["processed"] == 5
    assert counted == []
    assert service._last_received == {}
    assert public.last_heartbeat("discord-bot") is None
