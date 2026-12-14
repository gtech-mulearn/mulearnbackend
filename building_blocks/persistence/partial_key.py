"""PartialKeyModel: a table whose primary key has more columns than the model can name.

Django 4.2 maps a primary key of one column only. For a table keyed on (a, b), the model marks
a as primary_key=True, so Django would treat a alone as the key: an instance's save() would
UPDATE ... WHERE a = %s and its delete() would DELETE ... WHERE a = %s, changing every row that
shares a. So on a PartialKeyModel:

- objects.create() inserts, as on any model;
- save() raises unless it's an insert (force_insert=True, which create() passes);
- an instance's delete() raises.

Change or delete rows with a QuerySet filtered on the whole key:
Model.objects.filter(a=..., b=...).update(...) or .delete().
"""

from django.db import models


class PartialKeyModel(models.Model):
    class Meta:
        abstract = True

    def save(self, *args, force_insert=False, **kwargs):
        if not force_insert:
            raise TypeError(
                f"{type(self).__name__}.save() would match rows on part of the primary key. Insert with"
                " objects.create(), and update with a QuerySet filtered on the whole key."
            )
        super().save(*args, force_insert=True, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError(
            f"{type(self).__name__}.delete() would match rows on part of the primary key. Delete with a"
            " QuerySet filtered on the whole key."
        )
