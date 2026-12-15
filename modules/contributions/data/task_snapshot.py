"""A read-only view of task_list, until the learning module owns tasks (a transitional read).

The contributions module needs a task's karma, interest group and organization when it records
and awards a submission. task_list belongs to learning, which doesn't exist yet, so this maps the
few columns it reads and refuses to write: save() and delete() raise, and so do its manager's
update(), bulk_create(), bulk_update() and delete(). It is listed under [reads] in
tests/architecture/allowlists/legacy_writers.toml, and goes when learning.public offers a task
snapshot.
"""

from django.db import models

_READ_ONLY = "TaskRow is a read-only snapshot of task_list: tasks are written by their owner."


class ReadOnlyQuerySet(models.QuerySet):
    """Refuses the bulk writes that would bypass TaskRow.save() and delete()."""

    def update(self, **kwargs):
        raise TypeError(_READ_ONLY)

    def bulk_create(self, objs, *args, **kwargs):
        raise TypeError(_READ_ONLY)

    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError(_READ_ONLY)

    def delete(self):
        raise TypeError(_READ_ONLY)


class TaskRow(models.Model):
    id = models.CharField(primary_key=True, max_length=36)
    hashtag = models.CharField(max_length=75)
    karma = models.IntegerField(null=True)
    # A submission made before bonus_time also earns bonus_karma; a variable-karma task's appraiser
    # chooses the karma (domain/ledger.approval_amount).
    bonus_time = models.DateTimeField(null=True)
    bonus_karma = models.IntegerField(null=True)
    variable_karma = models.BooleanField(default=False)
    ig_id = models.CharField(max_length=36, null=True)
    org_id = models.CharField(max_length=36, null=True)
    active = models.BooleanField()
    is_deleted = models.BooleanField(default=False)

    objects = ReadOnlyQuerySet.as_manager()

    class Meta:
        managed = False
        db_table = "task_list"

    def save(self, *args, **kwargs):
        raise TypeError(_READ_ONLY)

    def delete(self, *args, **kwargs):
        raise TypeError(_READ_ONLY)
