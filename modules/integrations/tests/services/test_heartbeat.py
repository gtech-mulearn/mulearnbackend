"""record_heartbeat and last_heartbeat (issue 0101)."""

import logging
from datetime import timedelta

import pytest

from building_blocks import clock
from modules.integrations import public
from modules.integrations.data import heartbeats
from modules.integrations.services import heartbeat as service
from modules.integrations.services.heartbeat import record_heartbeat

pytestmark = pytest.mark.usefixtures("memory_caches")


def test_the_latest_heartbeat_is_kept_per_client(counted):
    before = clock.now()
    record_heartbeat("discord-bot", 5, 9, 60)
    record_heartbeat("discord-bot", 2, 3, 60)
    record_heartbeat("other-bot", 7, 7, 30)

    beat = public.last_heartbeat("discord-bot")
    assert (beat.client, beat.processed, beat.channel_activity, beat.window_seconds) == ("discord-bot", 2, 3, 60)
    assert before <= beat.received_at <= clock.now()
    assert beat.received_at.utcoffset() == timedelta(0)
    assert public.last_heartbeat("other-bot").processed == 7


def test_no_heartbeat_reads_as_none():
    assert public.last_heartbeat("never-sent") is None


def test_it_is_kept_a_week_on_the_state_cache(monkeypatch, counted):
    kept = []
    monkeypatch.setattr(heartbeats.state, "set", lambda key, value, timeout: kept.append((key, timeout)))

    record_heartbeat("discord-bot", 1, 1, 60)

    assert kept == [("integrations:heartbeat:discord-bot", 7 * 24 * 3600)]


def test_each_heartbeat_adds_to_the_counters_by_client(counted):
    record_heartbeat("discord-bot", 5, 9, 60)
    record_heartbeat("discord-bot", 0, 4, 60)

    client = {"client": "discord-bot"}
    assert counted == [
        ("bot_heartbeats", 1, client),
        ("bot_events_processed", 5, client),
        ("bot_channel_activity", 9, client),
        ("bot_heartbeats", 1, client),
        ("bot_events_processed", 0, client),
        ("bot_channel_activity", 4, client),
    ]


@pytest.mark.parametrize(("processed", "activity", "window"), [(-1, 0, 60), (0, -1, 60), (0, 0, 0)])
def test_a_negative_count_or_an_empty_window_is_refused(counted, processed, activity, window):
    with pytest.raises(ValueError):
        record_heartbeat("discord-bot", processed, activity, window)

    assert public.last_heartbeat("discord-bot") is None
    assert counted == []


def test_the_last_heartbeat_gauge_reports_when_each_client_was_last_heard(counted):
    record_heartbeat("discord-bot", 1, 1, 60)
    record_heartbeat("other-bot", 1, 1, 60)

    observed = {obs.attributes["client"]: obs.value for obs in service._observe_last_received(None)}

    assert set(observed) == {"discord-bot", "other-bot"}
    assert observed["discord-bot"] == public.last_heartbeat("discord-bot").received_at.timestamp()


def test_a_state_cache_that_cant_be_reached_costs_only_the_kept_copy(monkeypatch, counted, caplog):
    def unreachable(*args, **kwargs):
        raise ConnectionError("state cache down")

    monkeypatch.setattr(heartbeats.state, "set", unreachable)

    with caplog.at_level(logging.WARNING, logger=service.__name__):
        beat = record_heartbeat("discord-bot", 5, 9, 60)

    assert beat.processed == 5
    assert [name for name, _, _ in counted] == ["bot_heartbeats", "bot_events_processed", "bot_channel_activity"]
    assert "discord-bot" in service._last_received
    assert "Could not keep discord-bot's latest heartbeat" in caplog.text


def test_a_dry_run_is_answered_but_measures_and_keeps_nothing(counted):
    beat = record_heartbeat("discord-bot", 5, 9, 60, dry_run=True)

    assert (beat.processed, beat.channel_activity) == (5, 9)
    assert counted == []
    assert service._last_received == {}
    assert public.last_heartbeat("discord-bot") is None


def test_a_dry_run_is_still_checked(counted):
    with pytest.raises(ValueError):
        record_heartbeat("discord-bot", -1, 0, 60, dry_run=True)


def test_a_heartbeat_kept_in_another_shape_reads_as_none(monkeypatch):
    monkeypatch.setattr(heartbeats, "load", lambda client: {"processed": 1, "seen": 2})

    assert public.last_heartbeat("discord-bot") is None


def test_recording_isnt_offered_to_other_modules():
    assert public.__all__ == ["last_heartbeat"]
