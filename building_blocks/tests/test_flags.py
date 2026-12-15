"""The feature flag store without its tables (issue 0074): declarations, bucketing, the snapshot and defaults.

The rows are faked (_read_rows) and the state alias is an in-memory cache, so nothing here needs
MySQL or Redis. The audit rows are tested on the MySQL tier (tests/mysql/test_flags_store.py).
"""

import logging
from datetime import date, datetime

import pytest
from django.apps import apps
from django.core.management import CommandError, call_command
from django.db import IntegrityError
from django.test import override_settings

from building_blocks import flags
from building_blocks.cache import state
from building_blocks.management.commands.flag import percent_of, shown

LOCAL = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "flags-default"},
    "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "flags-state"},
}
LATER = date(2099, 1, 1)


@pytest.fixture(autouse=True)
def store(monkeypatch):
    """No declared flags, an empty in-memory state alias, and rows read from ``store.rows``."""
    monkeypatch.setattr(flags, "_declared", {})
    monkeypatch.setattr(flags, "_last_warning", float("-inf"))
    reads = []

    class Store:
        rows: dict = {}

        @property
        def reads(self):
            return len(reads)

    fake = Store()

    def read_rows():
        reads.append(1)
        return dict(fake.rows)

    monkeypatch.setattr(flags, "_read_rows", read_rows)
    with override_settings(CACHES=LOCAL):
        state.delete(flags.SNAPSHOT_KEY)
        yield fake


def release(key="demo.feature", *, default=False, expires=LATER):
    return flags.declare(key, kind="release", owner="demo", expires=expires, default=default)


# ── declare ─────────────────────────────────────────────────────────────────


def test_declare_returns_the_key_and_records_the_flag():
    key = release()
    assert key == "demo.feature"
    assert flags.declared()[key] == flags.Flag(key, "release", "demo", LATER, False, None)


def test_the_same_declaration_twice_is_allowed_a_different_one_is_not():
    release()
    release()
    with pytest.raises(ValueError, match="already declared differently"):
        release(default=True)


@pytest.mark.parametrize(
    "key", ["", "Demo.feature", "demo..feature", ".demo", "demo.", "demo feature", "dé.mo", "1demo", "a" * 101]
)
def test_a_key_is_lowercase_dot_separated_segments(key):
    with pytest.raises(ValueError, match="flag key"):
        release(key)


def test_keys_may_use_underscores_hyphens_and_digits():
    assert release("contributions.ledger_writes") == "contributions.ledger_writes"
    assert release("schedule.org-aggregates2") == "schedule.org-aggregates2"


@pytest.mark.parametrize(
    "fields, error",
    [
        ({"kind": "beta"}, ValueError),
        ({"owner": " "}, ValueError),
        ({"owner": "x" * 65}, ValueError),
        ({"default": 0}, TypeError),
        ({"default": None}, TypeError),
        ({"expires": "2099-01-01"}, TypeError),
        ({"expires": datetime(2099, 1, 1)}, TypeError),
        ({"flip_by": "2099-01-01"}, TypeError),
    ],
)
def test_declare_refuses_bad_fields(fields, error):
    declaration = {"kind": "release", "owner": "demo", "expires": LATER, "default": False} | fields
    with pytest.raises(error):
        flags.declare("demo.feature", **declaration)
    assert "demo.feature" not in flags.declared()


def test_a_shadow_flag_declares_its_flip_by_date():
    with pytest.raises(ValueError, match="flip_by"):
        flags.declare("demo.shadow", kind="shadow", owner="demo", expires=LATER, default=False)
    flags.declare("demo.shadow", kind="shadow", owner="demo", expires=LATER, default=False, flip_by=LATER)


def test_declared_is_read_only():
    with pytest.raises(TypeError):
        flags.declared()["demo.feature"] = None


def test_discover_imports_every_app_s_flags_module(monkeypatch):
    found = []
    monkeypatch.setattr(flags, "autodiscover_modules", lambda name: found.append(name))
    flags.discover()
    assert found == ["flags"]


def test_ready_discovers_the_flags(monkeypatch):
    calls = []
    monkeypatch.setattr(flags, "discover", lambda: calls.append(1))
    apps.get_app_config("building_blocks").ready()
    assert calls == [1]


# ── is_on ───────────────────────────────────────────────────────────────────


def test_an_undeclared_flag_raises():
    with pytest.raises(LookupError, match="declare it"):
        flags.is_on("demo.typo")


@pytest.mark.parametrize("default", [True, False])
def test_a_flag_with_no_row_is_at_its_default(store, default):
    key = release(default=default)
    assert flags.is_on(key) is default
    assert flags.is_on(key, user_id="u1") is default


def test_a_row_overrides_the_default(store):
    on, off = release("demo.on"), release("demo.off", default=True)
    store.rows = {on: (True, 100), off: (False, 0)}
    assert flags.is_on(on) is True
    assert flags.is_on(off) is False


def test_a_disabled_row_is_off_whatever_its_percentage(store):
    key = release(default=True)
    store.rows = {key: (False, 100)}
    assert flags.is_on(key, user_id="u1") is False


def test_a_percent_rollout_turns_on_for_about_that_share_of_users_and_always_the_same_ones(store):
    key = release()
    store.rows = {key: (True, 30)}
    users = [f"user-{n}" for n in range(4000)]
    on = {user for user in users if flags.is_on(key, user_id=user)}
    assert 0.27 < len(on) / len(users) < 0.33
    assert on == {user for user in users if flags.is_on(key, user_id=user)}
    assert on == {user for user in users if flags.bucket(key, user) < 30}


def test_a_wider_rollout_keeps_the_users_it_already_had(store):
    key = release()
    users = [f"user-{n}" for n in range(1000)]
    store.rows = {key: (True, 10)}
    ten = {user for user in users if flags.is_on(key, user_id=user)}
    state.delete(flags.SNAPSHOT_KEY)
    store.rows = {key: (True, 50)}
    fifty = {user for user in users if flags.is_on(key, user_id=user)}
    assert ten < fifty


def test_each_flag_picks_its_own_users(store):
    first, second = release("demo.first"), release("demo.second")
    store.rows = {first: (True, 50), second: (True, 50)}
    users = [f"user-{n}" for n in range(1000)]
    assert {u for u in users if flags.is_on(first, user_id=u)} != {u for u in users if flags.is_on(second, user_id=u)}


def test_a_partial_rollout_without_a_user_reads_off(store):
    key = release(default=True)
    store.rows = {key: (True, 99)}
    assert flags.is_on(key) is False


def test_buckets_are_stable_across_processes():
    # A sha256 of "key:user_id": changing the hash would move every user of every rollout.
    assert [flags.bucket("demo.feature", f"user-{n}") for n in range(5)] == [
        flags.bucket("demo.feature", f"user-{n}") for n in range(5)
    ]
    assert flags.bucket("contributions.ledger_writes", "00000000-0000-4000-8000-000000000001") == 53
    assert flags.bucket("demo.feature", "user-1") == 32
    assert {flags.bucket("demo.feature", f"user-{n}") for n in range(2000)} == set(range(100))


# ── the snapshot ────────────────────────────────────────────────────────────


def test_the_rows_are_read_once_per_snapshot(store):
    key = release()
    store.rows = {key: (True, 100)}
    for _ in range(5):
        assert flags.is_on(key) is True
    assert store.reads == 1
    assert state.get(flags.SNAPSHOT_KEY) == {key: (True, 100)}


def test_the_snapshot_lives_for_30_seconds(store, monkeypatch):
    kept = {}
    monkeypatch.setattr(state, "set", lambda key, value, timeout: kept.update({key: timeout}))
    flags.is_on(release())
    assert kept == {flags.SNAPSHOT_KEY: 30}


def test_a_cleared_snapshot_is_read_again(store):
    key = release()
    flags.is_on(key)
    store.rows = {key: (True, 100)}
    assert flags.is_on(key) is False
    state.delete(flags.SNAPSHOT_KEY)
    assert flags.is_on(key) is True
    assert store.reads == 2


# ── the store down ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("default", [True, False])
def test_a_down_state_redis_reads_the_default(store, monkeypatch, default):
    key = release(default=default)
    store.rows = {key: (not default, 100)}

    def down(*args, **kwargs):
        raise ConnectionError("Redis is down")

    monkeypatch.setattr(state, "get", down)
    assert flags.is_on(key, user_id="u1") is default
    assert store.reads == 0


@pytest.mark.parametrize("default", [True, False])
def test_a_down_database_reads_the_default_and_isn_t_cached(store, monkeypatch, default):
    key = release(default=default)
    reads = []

    def down():
        reads.append(1)
        raise ConnectionError("MySQL is down")

    monkeypatch.setattr(flags, "_read_rows", down)
    assert flags.is_on(key) is default
    assert flags.is_on(key) is default
    assert len(reads) == 2
    assert state.get(flags.SNAPSHOT_KEY) is None


def test_the_store_down_warns_once_a_minute(store, monkeypatch, caplog):
    key = release()
    monkeypatch.setattr(flags, "_read_rows", lambda: (_ for _ in ()).throw(ConnectionError("down")))
    clock = [1000.0]
    monkeypatch.setattr(flags.time, "monotonic", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger="building_blocks.flags"):
        flags.is_on(key)
        flags.is_on(key)
        clock[0] += 59
        flags.is_on(key)
        clock[0] += 2
        flags.is_on(key)
    warnings = [record for record in caplog.records if record.name == "building_blocks.flags"]
    assert len(warnings) == 2
    assert warnings[0].exc_info is not None
    assert "demo.feature" in warnings[0].getMessage()


# ── overdue ─────────────────────────────────────────────────────────────────


def test_overdue_lists_expired_release_flags_and_shadow_flags_past_flip_by():
    today = date(2027, 1, 10)
    day_before, day = date(2027, 1, 9), date(2027, 1, 10)
    declared = [
        flags.Flag("demo.expired", "release", "demo", day_before, False),
        flags.Flag("demo.expires_today", "release", "demo", day, False),
        flags.Flag("demo.ops", "ops", "demo", day_before, False),
        flags.Flag("demo.kill", "kill", "demo", day_before, True),
        flags.Flag("demo.shadow_late", "shadow", "demo", LATER, False, day_before),
        flags.Flag("demo.shadow_today", "shadow", "demo", LATER, False, day),
    ]
    assert flags.overdue(declared, today) == [
        "demo.expired (owner demo): the release flag expired on 2027-01-09.",
        "demo.shadow_late (owner demo): the shadow flag had to flip by 2027-01-09.",
    ]


# ── setting a flag, before the database ─────────────────────────────────────


@pytest.mark.parametrize(
    "percent, reason, actor, match",
    [
        (True, "why", "me", "whole percentage"),
        (101, "why", "me", "whole percentage"),
        (-1, "why", "me", "whole percentage"),
        (50.0, "why", "me", "whole percentage"),
        (50, " ", "me", "reason"),
        (50, "x" * 256, "me", "reason"),
        (50, "why", "", "who made it"),
        (50, "why", "x" * 37, "who made it"),
    ],
)
def test_set_flag_refuses_bad_values_before_writing(monkeypatch, percent, reason, actor, match):
    key = release()
    monkeypatch.setattr(flags, "_write", lambda *args, **kwargs: pytest.fail("wrote"))
    with pytest.raises(ValueError, match=match):
        flags.set_flag(key, percent, reason=reason, actor=actor)


def test_set_flag_refuses_an_undeclared_flag():
    with pytest.raises(LookupError):
        flags.set_flag("demo.typo", 100, reason="why", actor="me")


@pytest.mark.parametrize("value, percent", [("on", 100), ("off", 0), ("0", 0), ("35", 35), ("100", 100)])
def test_the_command_reads_on_off_and_percentages(value, percent):
    assert percent_of(value) == percent


@pytest.mark.parametrize("value", ["ON", "101", "-1", "50%", "5.5", "half", ""])
def test_the_command_refuses_other_settings(value):
    with pytest.raises(CommandError, match="whole percentage"):
        percent_of(value)


def test_the_command_shows_a_state_as_on_off_or_a_percentage():
    assert shown(None) == "off"
    assert shown({"enabled": False, "rollout_percent": 100}) == "off"
    assert shown({"enabled": True, "rollout_percent": 100}) == "on"
    assert shown({"enabled": True, "rollout_percent": 25}) == "25%"


def test_the_command_refuses_an_undeclared_flag_or_a_missing_setting():
    with pytest.raises(CommandError, match="No flag 'demo.typo' is declared"):
        call_command("flag", "set", "demo.typo", "on", "--reason", "why", "--by", "me")
    with pytest.raises(CommandError, match="Usage"):
        call_command("flag", "set", release())


def test_the_command_reports_a_row_created_at_the_same_moment(monkeypatch):
    key = release()

    def taken(*args, **kwargs):
        raise IntegrityError(1062, "Duplicate entry")

    monkeypatch.setattr(flags, "set_flag", taken)
    with pytest.raises(CommandError, match="at the same moment, and nothing was saved: run it again"):
        call_command("flag", "set", key, "on", "--reason", "why", "--by", "me")
