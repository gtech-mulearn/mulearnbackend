"""The cache and state Redis aliases (issue 0071, ADR-043).

Nothing here connects to Redis: settings are read in a subprocess that only runs django.setup(),
the aliases are swapped for in-memory caches, and the eviction check gets a fake client.
"""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.cache import caches
from django.test import override_settings

from building_blocks import cache as redis_cache
from building_blocks import config
from building_blocks.config import ConfigError, RedisURL, Setting

ROOT = Path(__file__).resolve().parents[2]

LOCAL = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "aliases-default"},
    "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "aliases-state"},
}


# ── settings ────────────────────────────────────────────────────────────────


def read_settings(**env):
    """The Redis settings as django.setup() builds them for this environment."""
    script = (
        "import json, django; django.setup(); from django.conf import settings as s; "
        "print(json.dumps({'caches': s.CACHES, 'broker': s.CELERY_BROKER_URL, "
        "'results': s.CELERY_RESULT_BACKEND, 'channels': s.CHANNEL_LAYERS}))"
    )
    environment = {**os.environ, "DATABASE_ENGINE": "django.db.backends.sqlite3", "DATABASE_NAME": ":memory:"}
    # Empty, not removed: removed, decouple would fall back to a developer's .env. Empty means the default.
    for name in ("REDIS_CACHE_URL", "REDIS_STATE_URL"):
        environment[name] = ""
    environment.update(env)
    result = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_without_the_new_settings_redis_is_where_it_was_today():
    found = read_settings(REDIS_HOST="redis.internal", REDIS_PORT="6390")

    assert found["caches"]["default"]["LOCATION"] == "redis://redis.internal:6390/1"
    assert found["caches"]["state"]["LOCATION"] == "redis://redis.internal:6390/2"
    assert found["broker"] == "redis://redis.internal:6390/2"
    assert found["results"] == "redis://redis.internal:6390/2"
    assert found["channels"]["default"]["CONFIG"]["hosts"] == [["redis.internal", 6390]]


def test_an_empty_url_means_the_default():
    found = read_settings(REDIS_HOST="redis.internal", REDIS_PORT="6390", REDIS_CACHE_URL="", REDIS_STATE_URL="")

    assert found["caches"]["default"]["LOCATION"] == "redis://redis.internal:6390/1"
    assert found["caches"]["state"]["LOCATION"] == "redis://redis.internal:6390/2"


def test_the_urls_move_the_cache_the_state_alias_and_the_broker():
    found = read_settings(
        REDIS_HOST="redis.internal",
        REDIS_PORT="6390",
        REDIS_CACHE_URL="redis://cache.internal:6379/0",
        REDIS_STATE_URL="redis://state.internal:6379/2",
    )

    assert found["caches"]["default"]["LOCATION"] == "redis://cache.internal:6379/0"
    assert found["caches"]["state"]["LOCATION"] == "redis://state.internal:6379/2"
    assert found["broker"] == "redis://state.internal:6379/2"
    assert found["results"] == "redis://state.internal:6379/2"
    # The channel layer isn't part of this split: it stays on REDIS_HOST.
    assert found["channels"]["default"]["CONFIG"]["hosts"] == [["redis.internal", 6390]]


def test_only_the_two_redis_aliases_are_defined():
    found = read_settings(REDIS_HOST="redis.internal", REDIS_PORT="6390")

    assert set(found["caches"]) == {"default", "state"}


def test_both_aliases_have_a_prefix_and_socket_timeouts():
    built = redis_cache.redis_caches("redis://c:1/0", "redis://s:2/2")

    for alias, prefix in (("default", "be"), ("state", "be-state")):
        entry = built[alias]
        assert entry["BACKEND"] == "django_redis.cache.RedisCache"
        assert entry["KEY_PREFIX"] == prefix
        assert entry["OPTIONS"]["CLIENT_CLASS"] == "django_redis.client.DefaultClient"
        assert entry["OPTIONS"]["SOCKET_CONNECT_TIMEOUT"] == 0.25
        assert entry["OPTIONS"]["SOCKET_TIMEOUT"] == 0.5
    assert built["default"]["LOCATION"] == "redis://c:1/0"
    assert built["state"]["LOCATION"] == "redis://s:2/2"


def test_the_default_urls_are_todays_databases():
    assert redis_cache.default_cache_url("h", 6379) == "redis://h:6379/1"
    assert redis_cache.default_state_url("h", 6379) == "redis://h:6379/2"


def test_the_new_settings_are_declared_as_secret_redis_urls():
    import mulearnbackend.settings  # noqa: F401  declares them

    for name in ("REDIS_CACHE_URL", "REDIS_STATE_URL"):
        setting = config.declared()[name]
        assert setting.type is RedisURL
        assert setting.secret
        assert setting.required_in == frozenset()


# ── the RedisURL type ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw", ["redis://h:6379/0", "rediss://:pw@h:6380/2", "unix:///run/redis.sock?db=1", "redis://h", ""]
)
def test_redis_urls_are_accepted(raw):
    assert config.parse(Setting("R", RedisURL), raw) == raw


@pytest.mark.parametrize("raw", ["localhost:6379", "http://h:6379/0", "redis://"])
def test_other_values_are_refused(raw):
    with pytest.raises(ConfigError, match="R must be a redis"):
        config.parse(Setting("R", RedisURL), raw)


def test_a_secret_redis_url_is_never_printed():
    with pytest.raises(ConfigError) as error:
        config.parse(Setting("R", RedisURL, secret=True), "http://:hunter2@h")
    assert "hunter2" not in str(error.value)


# ── the state alias ─────────────────────────────────────────────────────────


@override_settings(CACHES=LOCAL)
def test_state_is_the_state_alias_not_the_default_cache():
    redis_cache.state.set("k", "state-value")

    assert caches["state"].get("k") == "state-value"
    assert caches["default"].get("k") is None
    caches["state"].clear()


# ── the eviction warning ────────────────────────────────────────────────────


class FakeRedis:
    def __init__(self, policy=None, error=None):
        self.policy, self.error, self.calls = policy, error, []

    def config_get(self, pattern):
        self.calls.append(pattern)
        if self.error:
            raise self.error
        return {"maxmemory-policy": self.policy}


def test_the_warning_fires_when_the_state_instance_evicts(caplog):
    with caplog.at_level(logging.INFO, logger="building_blocks.cache"):
        policy = redis_cache.warn_if_state_evicts(client=FakeRedis("allkeys-lru"))

    assert policy == "allkeys-lru"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "allkeys-lru" in warnings[0].getMessage()
    assert "noeviction" in warnings[0].getMessage()


def test_no_warning_when_the_state_instance_never_evicts(caplog):
    client = FakeRedis("noeviction")
    with caplog.at_level(logging.INFO, logger="building_blocks.cache"):
        assert redis_cache.warn_if_state_evicts(client=client) == "noeviction"

    assert client.calls == ["maxmemory-policy"]
    assert caplog.records == []


def test_an_unreadable_policy_is_logged_and_never_raises(caplog):
    with caplog.at_level(logging.INFO, logger="building_blocks.cache"):
        policy = redis_cache.warn_if_state_evicts(client=FakeRedis(error=ConnectionError("refused")))

    assert policy is None
    assert [r.levelno for r in caplog.records] == [logging.INFO]


@override_settings(CACHES=LOCAL)
def test_a_state_alias_that_isnt_redis_is_not_checked(monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("must not connect")

    monkeypatch.setattr(redis_cache, "_redis_client", never)

    assert redis_cache.warn_if_state_evicts() is None


@pytest.mark.parametrize("module", ["mulearnbackend.wsgi", "mulearnbackend.asgi"])
def test_web_processes_check_the_state_instance_at_startup(module, monkeypatch):
    from building_blocks import db_connections

    calls = []
    monkeypatch.setattr(redis_cache, "warn_if_state_evicts", lambda: calls.append(module))
    # Importing the ASGI module turns on its connection guard (issue 0046): off again afterwards.
    monkeypatch.setattr(db_connections, "_under_asgi", db_connections._under_asgi)
    monkeypatch.delitem(sys.modules, module, raising=False)

    __import__(module)

    assert calls == [module]


def test_celery_workers_check_the_state_instance_at_startup(monkeypatch):
    from celery.signals import worker_init

    import mulearnbackend.celery as celery_app

    calls = []
    monkeypatch.setattr(redis_cache, "warn_if_state_evicts", lambda: calls.append("worker"))

    celery_app.check_state_redis(sender=None)
    worker_init.send(sender=None)

    assert calls == ["worker", "worker"]


# ── review fixes ────────────────────────────────────────────────────────────


def test_a_failing_cache_is_a_miss_but_a_failing_state_store_is_an_error():
    # ADR-043: the default cache treats a down Redis as a miss; locks and limits must never.
    aliases = redis_cache.redis_caches("redis://c:6379/1", "redis://s:6379/2")

    assert aliases["default"]["OPTIONS"]["IGNORE_EXCEPTIONS"] is True
    assert "IGNORE_EXCEPTIONS" not in aliases["state"]["OPTIONS"]


class EmptyConfigRedis:
    """A managed Redis that answers CONFIG GET with nothing instead of an error."""

    def config_get(self, name):
        return {}


def test_an_empty_policy_reply_is_unknown_not_a_warning(caplog):
    with caplog.at_level(logging.INFO, logger="building_blocks.cache"):
        assert redis_cache.warn_if_state_evicts(EmptyConfigRedis()) is None

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Couldn't read maxmemory-policy" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("raw", ["redis://:secret@", "rediss://", "redis:///2"])
def test_a_redis_url_without_a_host_is_refused(raw):
    with pytest.raises(ConfigError):
        config.parse(Setting("REDIS_STATE_URL", RedisURL, secret=True), raw)


# ── claims ──────────────────────────────────────────────────────────────────


def test_a_claim_is_let_go_only_by_its_holder():
    from django.core.cache.backends.locmem import LocMemCache

    store = LocMemCache("claim-test", {})
    first = redis_cache.claim(store, "k", 60)
    assert isinstance(first, str) and len(first) >= 32
    assert redis_cache.claim(store, "k", 60) is None  # taken

    redis_cache.let_go(store, "k", "a lapsed holder's token")
    assert store.get("k") == first

    redis_cache.let_go(store, "k", first)
    assert store.get("k") is None

    second = redis_cache.claim(store, "k", 60)
    assert second is not None and second != first
    store.clear()


def test_a_claim_is_added_with_its_timeout_so_it_lapses():
    from django.core.cache.backends.locmem import LocMemCache

    store = LocMemCache("claim-lapse-test", {})
    seen = {}
    store.add = lambda key, value, timeout=None: seen.setdefault("timeout", timeout) or True
    assert redis_cache.claim(store, "k", 90) is not None
    assert seen == {"timeout": 90}
