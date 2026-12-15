"""Replay and purge without a database (issue 0063): which letters can be replayed, the commands'
arguments, and the daily purge's wiring.

Replaying and purging rows is in building_blocks/tests/mysql/test_dead_letter_replay.py and
test_messaging_purge.py. Each test here gets an empty consumer registry.
"""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from celery import current_app
from celery.schedules import crontab
from django.core.management import CommandError, call_command

from building_blocks.messaging import consumer as consumer_module
from building_blocks.messaging import registry, replay, retention
from building_blocks.messaging.consumer import consumer
from building_blocks.messaging.events import IntegrationEvent
from building_blocks.messaging.models import DeadLetter
from building_blocks.messaging.registry import Subscription, subscribe, subscription_of
from building_blocks.tasks import QUEUE_TIME_LIMITS
from mulearnbackend.celery_schedules import SCHEDULES


@dataclass(frozen=True)
class Turned(IntegrationEvent):
    EVENT_TYPE = "replay_rules.turned"
    VERSION = 2
    PRODUCER = "replay_rules"


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch):
    monkeypatch.setattr(registry, "_subscriptions", {})
    monkeypatch.setattr(consumer_module, "_consumers", {})
    yield
    for name in [name for name in current_app.tasks if name.startswith("consumers.replay_rules.")]:
        current_app.tasks.pop(name)


def handler(envelope):
    return None


# A manage.py process: Django set up, nothing else imported. Which of the modules a worker imports
# at start (the app's task modules and every app's tasks.py) it has before and after load_consumers.
FRESH_PROCESS = """
import importlib.util, json, sys
import django
django.setup()
from django.apps import apps
from celery import current_app
from building_blocks.messaging import replay
worker = list(current_app.loader.default_modules) + [
    f"{app.name}.tasks" for app in apps.get_app_configs() if importlib.util.find_spec(f"{app.name}.tasks")
]
before = [name for name in worker if name not in sys.modules]
replay.load_consumers()
print(json.dumps({"before": before, "after": [name for name in worker if name not in sys.modules]}))
"""


def letter(consumer_name="replay_rules.watch", envelope_type="org.mulearn.replay_rules.turned.v2"):
    return DeadLetter(id=7, consumer=consumer_name, event_id="e", envelope={"type": envelope_type}, attempts=8)


# ── the registry ────────────────────────────────────────────────────────────


def test_a_subscription_lists_its_versions_in_order():
    assert Subscription("replay_rules.watch", frozenset({3, 1, 2})).versions == "v1, v2, v3"


def test_subscription_of_finds_one_consumers_subscription_to_a_type():
    subscribe(Turned, accepts={1, 2})(consumer("replay_rules.watch", queue="default")(handler))

    assert subscription_of("replay_rules.watch", "replay_rules.turned") == Subscription(
        "replay_rules.watch", frozenset({1, 2})
    )
    assert subscription_of("replay_rules.other", "replay_rules.turned") is None
    assert subscription_of("replay_rules.watch", "replay_rules.stopped") is None


# ── which letters can be replayed ───────────────────────────────────────────


def test_a_letter_its_consumer_takes_can_be_replayed():
    subscribe(Turned)(consumer("replay_rules.watch", queue="default")(handler))

    assert replay.why_not(letter()) is None


@pytest.mark.parametrize(
    "dead_letter, reason",
    [
        (letter(consumer_name="replay_rules.gone"), "there is no consumer called replay_rules.gone"),
        (
            letter(envelope_type="org.mulearn.replay_rules.stopped.v1"),
            "replay_rules.watch doesn't subscribe to replay_rules.stopped",
        ),
        (
            letter(envelope_type="org.mulearn.replay_rules.turned.v3"),
            "replay_rules.watch takes replay_rules.turned v2, not v3",
        ),
        (letter(envelope_type="turned"), "its envelope has no event type to read"),
        (DeadLetter(id=7, consumer="replay_rules.watch", envelope={}), "its envelope has no event type to read"),
        (
            DeadLetter(id=7, consumer="replay_rules.watch", envelope=["not", "a", "dict"]),
            "its envelope has no event type",
        ),
    ],
)
def test_a_letter_its_consumer_cant_take_says_why(dead_letter, reason):
    subscribe(Turned)(consumer("replay_rules.watch", queue="default")(handler))

    assert replay.why_not(dead_letter).startswith(reason)


# ── the commands' arguments ─────────────────────────────────────────────────


def test_load_consumers_imports_in_a_fresh_process_what_a_worker_imports():
    env = {**os.environ, "DATABASE_ENGINE": "django.db.backends.sqlite3", "DATABASE_NAME": ":memory:"}
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, "-c", FRESH_PROCESS], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    missing = json.loads(result.stdout.strip().splitlines()[-1])

    assert "building_blocks.messaging.retention" in missing["before"]
    assert missing["after"] == []


@pytest.mark.parametrize(
    "args, message",
    [
        ((), "Choose the letters: --consumer <name>, --id <n>, or --all"),
        (("--all", "--consumer", "replay_rules.watch"), "--all can't be combined"),
        (("--all", "--id", "3"), "--all can't be combined"),
    ],
)
def test_replay_needs_the_letters_chosen(args, message):
    with pytest.raises(CommandError, match=message):
        call_command("replay_dead_letters", *args)


def test_the_purge_refuses_a_database_other_than_mysql():
    with pytest.raises(RuntimeError, match="needs MySQL, not sqlite"):
        retention.purge()


# ── the daily purge ─────────────────────────────────────────────────────────


def test_the_daily_purge_is_a_bulk_task_scheduled_every_day():
    task = current_app.tasks["building_blocks.messaging.purge_daily"]
    entry = SCHEDULES["messaging-purge-daily"]

    assert (task.queue, task.idempotent) == ("bulk", True)
    assert entry["task"] == task.name
    assert entry["schedule"] == crontab(hour=21, minute=15)


def test_the_daily_purge_starts_no_batch_after_its_budget_well_inside_the_bulk_queues_time_limit():
    soft_limit, _hard_limit = QUEUE_TIME_LIMITS["bulk"]

    assert retention.TASK_BUDGET_SECONDS < soft_limit
