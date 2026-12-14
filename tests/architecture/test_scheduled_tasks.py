"""Every beat entry claims its slots (issue 0067, building_blocks/scheduling.py).

A beat entry's task must be wrapped in scheduled(name), name being the entry's SCHEDULES key, and
the entry must be a crontab: slots come from crontab times, which every beat computes alike.
The beat must use SlotScheduler, which stamps each message with its slot.
"""

from celery.schedules import crontab
from celery.utils.imports import symbol_by_name
from django.conf import settings

from building_blocks.scheduling import SlotScheduler
from mulearnbackend.celery import app
from mulearnbackend.celery_schedules import SCHEDULES


def test_the_beat_uses_the_slot_scheduler():
    assert app.conf.beat_scheduler == settings.CELERY_BEAT_SCHEDULER
    assert symbol_by_name(settings.CELERY_BEAT_SCHEDULER) is SlotScheduler


def test_every_beat_entry_is_a_crontab():
    assert [name for name, entry in SCHEDULES.items() if not isinstance(entry["schedule"], crontab)] == []


def test_every_beat_entrys_task_claims_slots_under_the_entrys_name():
    app.loader.import_default_modules()
    wrong = {}
    for name, entry in SCHEDULES.items():
        task = app.tasks[entry["task"]]
        claimed_as = getattr(task.run, "schedule_name", None)
        if claimed_as != name:
            wrong[name] = claimed_as
    assert wrong == {}
