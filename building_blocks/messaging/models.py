"""The messaging tables: outbox, inbox, dead letters and idempotency records (issues 0058, 0059).

The DDL is db-scripts' messaging alter, vendored in schema/latest.sql. These models mirror it, and
tests/schema/test_model_parity.py checks that they still do.

Not mapped: outbox_event.relay_partition, a stored generated column (CRC32(subject) % 16). Django
4.2 has no GeneratedField, and a mapped column would be written on every insert, which MySQL
refuses (error 3105). The relay (issue 0061) reads it in SQL.
"""

from django.db import models

from building_blocks.persistence.partial_key import PartialKeyModel


class OutboxEvent(models.Model):
    """One event waiting for the relay, written in the same transaction as the change it reports."""

    id = models.BigAutoField(primary_key=True)
    event_id = models.CharField(max_length=36, unique=True)
    # The short EVENT_TYPE, such as contributions.submission_approved. The CloudEvents type is in the envelope.
    type = models.CharField(max_length=191)
    source = models.CharField(max_length=64)
    subject = models.CharField(max_length=191)
    envelope = models.JSONField()
    occurred_at = models.DateTimeField()
    claimed_until = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    attempts = models.IntegerField(default=0)

    class Meta:
        managed = False
        db_table = "outbox_event"


class InboxRecord(PartialKeyModel):
    """One event one consumer has handled. The key is (consumer, event_id)."""

    consumer = models.CharField(max_length=191, primary_key=True)
    event_id = models.CharField(max_length=36)
    processed_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "inbox_record"


class DeadLetter(models.Model):
    """An event a consumer gave up on, kept until someone resolves it."""

    id = models.BigAutoField(primary_key=True)
    consumer = models.CharField(max_length=191)
    event_id = models.CharField(max_length=36)
    envelope = models.JSONField()
    error = models.TextField()
    attempts = models.IntegerField()
    created_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        managed = False
        db_table = "dead_letter"


class IdempotencyRecord(PartialKeyModel):
    """The stored answer to one Idempotency-Key. The key is (scope, idem_key)."""

    scope = models.CharField(max_length=191, primary_key=True)
    idem_key = models.CharField(max_length=191)
    request_hash = models.CharField(max_length=64)
    status_code = models.SmallIntegerField(null=True)
    response = models.JSONField(null=True)
    expires_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "idempotency_record"
