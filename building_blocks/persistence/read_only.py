"""Read-only mappings of a table another part of the code owns.

A ReadOnlyModel's save() and delete() raise, and so do its manager's update(), bulk_create(),
bulk_update() and delete(), which would bypass them. Every one is listed under [reads] in
tests/architecture/allowlists/legacy_writers.toml, and tests/architecture/test_legacy_reads.py checks
that it refuses each write.
"""

from django.db import models


def _refuse(model) -> TypeError:
    name = model.__name__ if isinstance(model, type) else type(model).__name__
    return TypeError(f"{name} is a read-only mapping: its table is written by the code that owns it.")


class ReadOnlyQuerySet(models.QuerySet):
    """Refuses the bulk writes that would bypass a ReadOnlyModel's save() and delete()."""

    def update(self, **kwargs):
        raise _refuse(self.model)

    def bulk_create(self, objs, *args, **kwargs):
        raise _refuse(self.model)

    def bulk_update(self, objs, fields, batch_size=None):
        raise _refuse(self.model)

    def delete(self):
        raise _refuse(self.model)


class ReadOnlyModel(models.Model):
    objects = ReadOnlyQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        raise _refuse(self)

    def delete(self, *args, **kwargs):
        raise _refuse(self)
