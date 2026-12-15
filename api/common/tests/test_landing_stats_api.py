"""GET /api/v1/public/landing-stats/: the landing-page counters over cached HTTP (issue 0031).

The SQLite tier has no tables, so most tests replace the counting (LandingStats._compute) and use an
in-memory cache and channel layer; the MySQL test counts real rows.
"""

import json
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings as django_settings
from django.core.cache import caches
from django.urls import path
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from api.common import signals
from api.common.common_consumer import GlobalCount
from api.common.common_views import LandingStatsAPI
from api.common.landing_stats import LandingStats, landing_stats
from db.learning_circle import LearningCircle
from db.task import InterestGroup, KarmaActivityLog
from db.user import User

URL = "/api/v1/public/landing-stats/"
LOCAL_CACHES = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"landing-stats-{alias}"}
    for alias in ("default", "state")
}
IN_MEMORY_LAYER = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


@pytest.fixture
def local_cache(settings):
    settings.CACHES = LOCAL_CACHES
    settings.CHANNEL_LAYERS = IN_MEMORY_LAYER
    for alias in LOCAL_CACHES:
        caches[alias].clear()
    yield
    for alias in LOCAL_CACHES:
        caches[alias].clear()


@pytest.fixture
def counts(local_cache, monkeypatch):
    """The value each part counts (change one to simulate a write), and each part computed so far."""
    values = {
        "members": 120,
        "org_type_counts": [{"org_type": "College", "org_count": 7}],
        "enablers_mentors_count": [{"role__title": "Mentor", "role_count": 3}],
        "ig_count": 12,
        "learning_circle_count": 40,
        "karma_pow_count": {"karma_count": 9000, "pow_count": 310},
    }
    computed = []

    def compute(self, part):
        computed.append(part)
        return values[part]

    monkeypatch.setattr(LandingStats, "_compute", compute)
    return values, computed


def get(**headers):
    return APIClient().get(URL, **headers)


def cache_control(response):
    return {part.strip() for part in response.get("Cache-Control", "").split(",") if part.strip()}


def token():
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    payload = {
        "id": "0b6e4c1e-2f0a-4c8e-9a51-0c2e1b7f4d10",
        "muid": "asha@mulearn",
        "roles": [],
        "tokenType": "access",
        "expiry": expiry.strftime("%Y-%m-%d %H:%M:%S%z"),
    }
    return jwt.encode(payload, django_settings.SECRET_KEY, algorithm="HS256")


def test_anyone_gets_the_counters_in_the_standard_envelope(counts):
    values, _ = counts

    response = get()

    assert response.status_code == 200
    body = response.json()
    assert body["hasError"] is False
    assert body["code"] == "ok"
    assert body["response"] == values


def test_the_websocket_sends_the_same_counters(counts):
    class Layer:
        async def group_add(self, group, channel):
            pass

    sent = []
    consumer = GlobalCount()
    consumer.channel_layer = Layer()
    consumer.channel_name = "test"
    consumer.accept = lambda *args, **kwargs: None
    consumer.send = lambda text_data=None, **kwargs: sent.append(json.loads(text_data))

    consumer.connect()

    assert sent == [get().json()["response"]]


def test_browsers_and_shared_caches_may_keep_it_for_a_minute(counts):
    response = get()

    assert cache_control(response) == {"public", f"max-age={LandingStats.HTTP_MAX_AGE}"}
    assert LandingStats.HTTP_MAX_AGE == 60
    assert "authorization" in response["Vary"].lower()


def test_a_caller_with_a_token_gets_a_private_response(counts):
    response = get(HTTP_AUTHORIZATION=f"Bearer {token()}")

    assert response.status_code == 200
    assert {"private", "no-store"} <= cache_control(response)
    assert "public" not in cache_control(response)


def test_a_second_call_reads_the_cache(counts):
    _, computed = counts

    first = get().json()["response"]
    assert sorted(computed) == sorted(LandingStats.PARTS)
    computed.clear()
    second = get().json()["response"]

    assert second == first
    assert computed == []


def test_the_cache_keys_carry_a_version(counts):
    get()

    assert caches["default"].get("landing_stats:v1:members") == 120


def test_the_schema_documents_what_the_view_sends(counts):
    generator = SchemaGenerator(patterns=[path("api/v1/public/landing-stats/", LandingStatsAPI.as_view())])
    schema = generator.get_schema(request=None, public=True)

    def resolve(node):
        if "$ref" in node:
            return schema["components"]["schemas"][node["$ref"].rsplit("/", 1)[-1]]
        return node

    operation = schema["paths"]["/api/v1/public/landing-stats/"]["get"]
    envelope = resolve(operation["responses"]["200"]["content"]["application/json"]["schema"])
    body = get().json()
    assert set(envelope["properties"]) == set(body)
    assert set(resolve(envelope["properties"]["response"])["properties"]) == set(body["response"])


@pytest.mark.django_db
def test_a_new_member_is_counted_once_the_write_commits(counts, django_capture_on_commit_callbacks):
    values, _ = counts
    assert get().json()["response"]["members"] == 120
    layer = get_channel_layer()
    channel = async_to_sync(layer.new_channel)()
    async_to_sync(layer.group_add)("landing_stats", channel)
    values["members"] = 121

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        signals.db_signals(sender=User, instance=None, created=True)
    assert get().json()["response"]["members"] == 120  # not before the write commits

    for callback in callbacks:
        callback()

    assert get().json()["response"]["members"] == 121
    message = async_to_sync(layer.receive)(channel)
    assert message["type"] == "send_data"
    assert message["data"]["members"] == 121


@pytest.mark.django_db
def test_an_update_leaves_the_counts_cached(counts, django_capture_on_commit_callbacks):
    _, computed = counts
    get()
    computed.clear()

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        signals.db_signals(sender=User, instance=None, created=False)

    assert callbacks == []
    assert computed == []


@pytest.mark.mysql
@pytest.mark.django_db
def test_the_counts_are_the_databases(local_cache):
    data = get().json()["response"]

    assert data["members"] == User.objects.count()
    assert data["ig_count"] == InterestGroup.objects.count()
    assert data["learning_circle_count"] == LearningCircle.objects.count()
    assert data["karma_pow_count"]["pow_count"] == KarmaActivityLog.objects.count()
    assert data == landing_stats.snapshot()
