"""The contributions module's tables: managed = False mirrors of the DDL in schema/latest.sql.

Rows of other modules (users, tasks, organizations, interest groups) are referenced by id
columns, never ForeignKeys, so this module never joins into tables it doesn't own.
tests/schema/test_model_parity.py checks every model against the schema.
"""

from django.db import models


class KarmaActivityLogRow(models.Model):
    """A submission (karma_activity_log): the columns this module uses, plus issue 0080's four.

    Unmapped columns (mentor review, Discord message ids, remarks) keep their database defaults
    on insert and are left alone on update.
    """

    class Status(models.TextChoices):
        SUBMITTED = "submitted"
        PEER_APPROVED = "peer_approved"
        APPROVED = "approved"
        REJECTED = "rejected"
        REVERSED = "reversed"

    id = models.CharField(primary_key=True, max_length=36)
    user_id = models.CharField(max_length=36)
    task_id = models.CharField(max_length=36)
    karma = models.IntegerField(default=0)
    task_message_id = models.CharField(max_length=36, null=True)
    proof_link = models.CharField(max_length=500, null=True)
    peer_approved = models.BooleanField(null=True)
    peer_approved_by = models.CharField(max_length=36, null=True)
    appraiser_approved = models.BooleanField(null=True)
    appraiser_approved_by = models.CharField(max_length=36, null=True)
    # Issue 0080: the channel and its reference make a submission idempotent; NULL on legacy rows.
    source = models.CharField(max_length=32, null=True)
    source_ref = models.CharField(max_length=191, null=True)
    status = models.CharField(max_length=13, choices=Status.choices, null=True)
    award_generation = models.IntegerField(default=0)
    created_by = models.CharField(max_length=36)
    created_at = models.DateTimeField()
    updated_by = models.CharField(max_length=36)
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "karma_activity_log"


class WalletRow(models.Model):
    """A wallet's karma, the projection of the ledger. Never maps coin, which is frozen (ADR-054).

    Signup creates wallets (legacy code until issue 0099), so this model only updates karma,
    through a QuerySet with an F() expression; an insert would miss the unmapped NOT NULL columns.
    """

    id = models.CharField(primary_key=True, max_length=36)
    user_id = models.CharField(max_length=36, unique=True)
    karma = models.BigIntegerField(default=0)
    karma_last_updated_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "wallet"


_NEVER_EDITED = "Ledger entries are never edited: append a reversal or an adjustment instead."
_NEVER_DELETED = "Ledger entries are never deleted: append a reversal instead."


class AppendOnlyQuerySet(models.QuerySet):
    """Refuses the bulk writes that would bypass LedgerEntryRow.save() and delete().

    bulk_create() still appends, but never as an upsert: with update_conflicts=True, MySQL's
    ON DUPLICATE KEY UPDATE would overwrite the entry that already holds the key."""

    def update(self, **kwargs):
        raise TypeError(_NEVER_EDITED)

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_conflicts:
            raise TypeError(_NEVER_EDITED)
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError(_NEVER_EDITED)

    def delete(self):
        raise TypeError(_NEVER_DELETED)


class LedgerEntryRow(models.Model):
    """One karma change in karma_ledger_entry, append-only (ADR-004).

    Entries are never edited or deleted: an instance's save() only inserts, its delete() raises,
    and its manager refuses update(), bulk_update(), delete() and a bulk_create() upsert, which
    would bypass both.
    Removing an award appends a reversal. org_id and ig_id are the task's organization
    and interest group when the entry was written (decision 2, 2026-12-15); scope is derived from
    them when karma_period_total is built.
    """

    class EntryType(models.TextChoices):
        AWARD = "award"
        REVERSAL = "reversal"
        PENALTY = "penalty"
        ADJUSTMENT = "adjustment"
        OPENING = "opening"

    id = models.BigAutoField(primary_key=True)
    entry_uuid = models.CharField(max_length=36, unique=True)
    user_id = models.CharField(max_length=36)
    submission_id = models.CharField(max_length=36, null=True)
    entry_type = models.CharField(max_length=10, choices=EntryType.choices)
    amount = models.IntegerField()
    source = models.CharField(max_length=32)
    source_ref = models.CharField(max_length=191)
    reverses_entry_id = models.BigIntegerField(null=True, unique=True)
    period = models.CharField(max_length=7)
    org_id = models.CharField(max_length=36, null=True)
    ig_id = models.CharField(max_length=36, null=True)
    reason = models.CharField(max_length=255, null=True)
    created_by = models.CharField(max_length=36, null=True)
    created_at = models.DateTimeField()

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        managed = False
        db_table = "karma_ledger_entry"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise TypeError(_NEVER_EDITED)
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError(_NEVER_DELETED)
