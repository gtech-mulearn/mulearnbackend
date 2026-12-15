"""manage.py flag writes each change with its audit row, in one transaction (issue 0074).

feature_flag and feature_flag_change exist only on the MySQL tier, loaded from schema/latest.sql.
The state alias is an in-memory cache, so nothing here needs Redis.
"""

import io
import threading
import time
from datetime import date, datetime, timezone

import pytest
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.test import override_settings

from building_blocks import flags
from building_blocks.cache import state
from building_blocks.models import FeatureFlag, FeatureFlagChange

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

LOCAL = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "flags-store-default"},
    "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "flags-store-state"},
}
KEY = "demo.store"
SHADOW = "demo.shadow"
EXPIRES = date(2099, 6, 30)
FLIP_BY = date(2099, 1, 31)
ACTOR = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def declared(monkeypatch):
    monkeypatch.setattr(flags, "_declared", {})
    flags.declare(KEY, kind="release", owner="demo", expires=EXPIRES, default=False)
    flags.declare(SHADOW, kind="shadow", owner="demo", expires=EXPIRES, default=True, flip_by=FLIP_BY)
    with override_settings(CACHES=LOCAL):
        state.delete(flags.SNAPSHOT_KEY)
        yield


def run(*args):
    out = io.StringIO()
    call_command("flag", *args, stdout=out)
    return out.getvalue()


def set_it(setting, key=KEY, reason="why", by=ACTOR):
    return run("set", key, setting, "--reason", reason, "--by", by)


def changes(key=KEY):
    return list(
        FeatureFlagChange.objects.filter(flag_key=key)
        .order_by("id")
        .values_list("before_state", "after_state", "actor", "reason")
    )


def state_of(percent, *, kind="release", flip_by=None):
    return {
        "enabled": percent > 0,
        "rollout_percent": percent,
        "kind": kind,
        "owner": "demo",
        "expires_at": EXPIRES.isoformat(),
        "flip_by": flip_by,
    }


def test_the_first_change_creates_the_row_and_its_audit_row(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        out = set_it("10", reason="  First 10% of learners  ")

    assert out == "demo.store: off -> 10%.\n"
    row = FeatureFlag.objects.get(flag_key=KEY)
    assert (row.kind, row.enabled, row.rollout_percent, row.owner, row.updated_by) == (
        "release",
        True,
        10,
        "demo",
        ACTOR,
    )
    assert row.expires_at == datetime(2099, 6, 30, tzinfo=timezone.utc)
    assert row.flip_by is None
    assert changes() == [(None, state_of(10), ACTOR, "First 10% of learners")]
    change = FeatureFlagChange.objects.get(flag_key=KEY)
    assert change.changed_at == row.updated_at


def test_each_later_change_records_the_state_before_and_after(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        set_it("10")
        assert set_it("on", reason="all of them") == "demo.store: 10% -> on.\n"
        assert set_it("off", reason="drift", by="ops-oncall") == "demo.store: on -> off.\n"

    assert changes() == [
        (None, state_of(10), ACTOR, "why"),
        (state_of(10), state_of(100), ACTOR, "all of them"),
        (state_of(100), state_of(0), "ops-oncall", "drift"),
    ]
    row = FeatureFlag.objects.get(flag_key=KEY)
    assert (row.enabled, row.rollout_percent, row.updated_by) == (False, 0, "ops-oncall")


def test_a_shadow_flag_s_row_keeps_its_flip_by_date():
    set_it("on", key=SHADOW)
    row = FeatureFlag.objects.get(flag_key=SHADOW)
    assert (row.kind, row.flip_by) == ("shadow", datetime(2099, 1, 31, tzinfo=timezone.utc))
    assert changes(SHADOW)[0][1] == state_of(100, kind="shadow", flip_by=FLIP_BY.isoformat())


def test_the_row_and_its_audit_row_are_written_together(monkeypatch):
    set_it("10")

    def refuse(**fields):
        raise RuntimeError("the audit row failed")

    monkeypatch.setattr(FeatureFlagChange.objects, "create", refuse)
    with pytest.raises(RuntimeError, match="audit row"):
        set_it("on")

    row = FeatureFlag.objects.get(flag_key=KEY)
    assert (row.enabled, row.rollout_percent) == (True, 10)
    assert len(changes()) == 1


@pytest.mark.parametrize(
    "args, message",
    [
        (("set", "demo.typo", "on", "--reason", "why", "--by", ACTOR), "No flag 'demo.typo' is declared"),
        (("set", KEY, "half", "--reason", "why", "--by", ACTOR), "whole percentage"),
        (("set", KEY, "on", "--by", ACTOR), "reason"),
        (("set", KEY, "on", "--reason", "why"), "who made it"),
        (("set", KEY, "on", "--reason", "why", "--by", "x" * 37), "who made it"),
    ],
)
def test_a_refused_change_writes_nothing(args, message):
    with pytest.raises(CommandError, match=message):
        run(*args)
    assert not FeatureFlag.objects.exists()
    assert not FeatureFlagChange.objects.exists()


def test_a_change_shows_at_once_in_is_on(django_capture_on_commit_callbacks):
    assert flags.is_on(KEY) is False  # no row: the default, and a snapshot is cached
    assert state.get(flags.SNAPSHOT_KEY) == {}

    with django_capture_on_commit_callbacks(execute=True):
        set_it("on")
    assert state.get(flags.SNAPSHOT_KEY) is None
    assert flags.is_on(KEY) is True

    with django_capture_on_commit_callbacks(execute=True):
        set_it("50")
    users = [f"user-{n}" for n in range(400)]
    on = [user for user in users if flags.is_on(KEY, user_id=user)]
    assert on == [user for user in users if flags.bucket(KEY, user) < 50]
    assert flags.is_on(KEY) is False


def test_the_snapshot_is_cleared_on_commit_not_before(django_capture_on_commit_callbacks):
    # Cleared before the commit, another process could read the old rows and cache them again.
    assert flags.is_on(KEY) is False
    with django_capture_on_commit_callbacks() as callbacks:
        set_it("on")
        assert state.get(flags.SNAPSHOT_KEY) == {}
    assert state.get(flags.SNAPSHOT_KEY) == {}
    for callback in callbacks:
        callback()
    assert state.get(flags.SNAPSHOT_KEY) is None


def test_is_on_reads_the_rows_from_the_database():
    FeatureFlag.objects.create(
        flag_key=SHADOW,
        kind="shadow",
        enabled=False,
        rollout_percent=0,
        owner="demo",
        updated_at=datetime.now(timezone.utc),
    )
    assert flags.is_on(KEY) is False  # no row: its default
    assert flags.is_on(SHADOW) is False  # its row, not its default (on)
    assert state.get(flags.SNAPSHOT_KEY) == {SHADOW: (False, 0)}


def test_list_shows_every_declared_flag_with_its_state():
    set_it("25")
    assert run("list").splitlines() == [
        "demo.shadow: default (default on; shadow, owner demo, expires 2099-06-30, flip by 2099-01-31)",
        "demo.store: 25% (default off; release, owner demo, expires 2099-06-30)",
    ]


# ── two changes at once ─────────────────────────────────────────────────────

WAIT = 10  # seconds a thread waits for the other before the test fails


def lock_waits():
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM performance_schema.data_lock_waits")
        return cursor.fetchone()[0]


def race(*calls):
    """Run each call in a thread with its own connection; return each one's result or exception."""
    outcomes = [None] * len(calls)

    def run(index, call):
        try:
            outcomes[index] = call()
        except Exception as error:
            outcomes[index] = error
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(index, call)) for index, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a thread never finished"
    return outcomes


@pytest.fixture
def committed():
    """transaction=True commits, so the test deletes its rows."""
    yield
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM feature_flag_change WHERE flag_key IN (%s, %s)", [KEY, SHADOW])
        cursor.execute("DELETE FROM feature_flag WHERE flag_key IN (%s, %s)", [KEY, SHADOW])


@pytest.mark.django_db(transaction=True, available_apps=["building_blocks"])
@pytest.mark.parametrize("run", range(20))
def test_a_change_waits_for_one_in_progress_so_the_audit_chain_holds(committed, monkeypatch, run):
    # set_flag locks the row before it reads the state before. A second change waits for the
    # first to commit, then records the first one's state after as its own state before.
    flags.set_flag(KEY, 10, reason="start", actor=ACTOR)
    holding, second_done = threading.Event(), threading.Event()
    blocked = []
    real = flags._state

    def state_once_the_other_waits(row):
        if not holding.is_set():
            holding.set()
            deadline = time.monotonic() + WAIT
            while not (second_done.is_set() or lock_waits()) and time.monotonic() < deadline:
                time.sleep(0.005)
            blocked.append(not second_done.is_set() and lock_waits() > 0)
        return real(row)

    def second():
        try:
            assert holding.wait(WAIT), "the first change never read its row"
            return flags.set_flag(KEY, 0, reason="second", actor=ACTOR)
        finally:
            second_done.set()

    monkeypatch.setattr(flags, "_state", state_once_the_other_waits)

    first, then = race(lambda: flags.set_flag(KEY, 100, reason="first", actor=ACTOR), second)

    assert blocked == [True], (first, then)
    assert (first.before, first.after, then.before, then.after) == (
        state_of(10),
        state_of(100),
        state_of(100),
        state_of(0),
    )
    assert [reason for *_, reason in changes()] == ["start", "first", "second"]
    assert [after for _, after, *_ in changes()] == [state_of(10), state_of(100), state_of(0)]
