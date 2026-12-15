"""The building blocks' tables. Django registers the models it finds here.

Every model is managed = False: db-scripts owns the DDL, and tests/schema/test_model_parity.py
checks each model against the vendored schema.
"""

from django.db import models

from building_blocks.authz.models import RoleLinkRow, RoleRow
from building_blocks.messaging.models import DeadLetter, IdempotencyRecord, InboxRecord, OutboxEvent
from building_blocks.persistence.partial_key import PartialKeyModel

__all__ = [
    "DeadLetter",
    "IdempotencyRecord",
    "InboxRecord",
    "OutboxEvent",
    "RoleLinkRow",
    "RoleRow",
    "ScheduleRun",
]


class ScheduleRun(PartialKeyModel):
    """One claimed slot of a beat entry (issues 0066 and 0067, building_blocks/scheduling.py).

    The key is (schedule, slot_start). claimed_by is the Celery task id of the run that claimed it.
    """

    class Status(models.TextChoices):
        RUNNING = "running"
        SUCCEEDED = "succeeded"
        FAILED = "failed"

    schedule = models.CharField(max_length=100, primary_key=True)
    slot_start = models.DateTimeField()
    claimed_by = models.CharField(max_length=191)
    claimed_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.RUNNING)

    class Meta:
        managed = False
        db_table = "schedule_run"
