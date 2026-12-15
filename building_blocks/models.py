"""The building blocks' tables. Django registers the models it finds here.

Every model is managed = False: db-scripts owns the DDL, and tests/schema/test_model_parity.py
checks each model against the vendored schema.
"""

from django.db import models

from building_blocks.auth.models import ServiceClient
from building_blocks.authz.models import RoleLinkRow, RoleRow
from building_blocks.messaging.models import DeadLetter, IdempotencyRecord, InboxRecord, OutboxEvent
from building_blocks.persistence.partial_key import PartialKeyModel

__all__ = [
    "DeadLetter",
    "FeatureFlag",
    "FeatureFlagChange",
    "IdempotencyRecord",
    "InboxRecord",
    "OutboxEvent",
    "RoleLinkRow",
    "RoleRow",
    "ScheduleRun",
    "ServiceClient",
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


class FeatureFlag(models.Model):
    """A feature flag someone has set (issue 0074, building_blocks/flags.py).

    A declared flag with no row is at its declared default. kind, owner, expires_at and flip_by
    are copied from the declaration whenever the flag is set.
    """

    class Kind(models.TextChoices):
        RELEASE = "release"
        OPS = "ops"
        KILL = "kill"
        SHADOW = "shadow"
        EXPERIMENT = "experiment"

    flag_key = models.CharField(max_length=100, primary_key=True)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    enabled = models.BooleanField(default=False)
    rollout_percent = models.PositiveSmallIntegerField(default=0)
    owner = models.CharField(max_length=64)
    expires_at = models.DateTimeField(null=True)
    flip_by = models.DateTimeField(null=True)
    updated_by = models.CharField(max_length=36, null=True)
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "feature_flag"


class FeatureFlagChange(models.Model):
    """One change to a feature flag: its state before (null for its first) and after, who made it and why."""

    id = models.BigAutoField(primary_key=True)
    flag_key = models.CharField(max_length=100)
    before_state = models.JSONField(null=True)
    after_state = models.JSONField()
    actor = models.CharField(max_length=36)
    reason = models.CharField(max_length=255)
    changed_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "feature_flag_change"
