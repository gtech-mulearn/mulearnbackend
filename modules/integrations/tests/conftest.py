"""Fixtures for this module's tests: in-memory caches, and counters that remember what was added."""

import uuid

import pytest
from django.test import override_settings

from modules.integrations.services import heartbeat as service

COUNTERS = {
    "heartbeats": "bot_heartbeats",
    "events_processed": "bot_events_processed",
    "channel_activity": "bot_channel_activity",
}


@pytest.fixture
def memory_caches():
    """Both cache aliases in memory, empty: nothing here touches Redis."""
    suffix = uuid.uuid4().hex
    caches = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"i-default-{suffix}"},
        "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"i-state-{suffix}"},
    }
    with override_settings(CACHES=caches):
        yield


class Counter:
    def __init__(self, name: str, added: list):
        self.name, self.added = name, added

    def add(self, amount, attributes=None):
        self.added.append((self.name, amount, dict(attributes or {})))


@pytest.fixture
def counted(monkeypatch):
    """What record_heartbeat adds to each counter, in order, without an OpenTelemetry provider."""
    added = []
    for attribute, name in COUNTERS.items():
        monkeypatch.setattr(service, attribute, Counter(name, added))
    monkeypatch.setattr(service, "_last_received", {})
    return added
