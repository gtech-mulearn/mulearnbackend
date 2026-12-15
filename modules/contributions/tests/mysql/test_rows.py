"""The contributions rows against the MySQL schema (issue 0081)."""

import uuid

import pytest
from django.conf import settings
from django.db import IntegrityError, transaction

from building_blocks import clock
from building_blocks.ids import uuid7_str
from modules.contributions.data.models import LedgerEntryRow
from modules.contributions.data.task_snapshot import TaskRow

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


def entry(**overrides):
    values = {
        "entry_uuid": uuid7_str(),
        "user_id": settings.SYSTEM_ADMIN_ID,  # the seeded user: user_id has a foreign key
        "entry_type": LedgerEntryRow.EntryType.AWARD,
        "amount": 200,
        "source": "test",
        "source_ref": f"test:{uuid.uuid4()}",
        "period": "2026-12",
        "created_at": clock.now(),
    }
    return LedgerEntryRow(**(values | overrides))


def test_an_entry_is_appended_and_read_back():
    appended = entry(ig_id=str(uuid.uuid4()), reason="probe")
    appended.save()

    read = LedgerEntryRow.objects.get(id=appended.id)
    assert (read.amount, read.entry_type, read.ig_id, read.org_id) == (200, "award", appended.ig_id, None)


def test_a_bulk_insert_appends_entries():
    appended = [entry(), entry(amount=50)]
    LedgerEntryRow.objects.bulk_create(appended)  # MySQL returns no ids, so find them by entry_uuid

    stored = LedgerEntryRow.objects.filter(entry_uuid__in=[row.entry_uuid for row in appended])
    assert sorted(stored.values_list("amount", flat=True)) == [50, 200]


def test_one_source_reference_is_one_entry():
    first = entry()
    first.save()

    with pytest.raises(IntegrityError), transaction.atomic():
        entry(source_ref=first.source_ref).save()


def test_an_entry_is_reversed_at_most_once():
    award = entry()
    award.save()
    entry(entry_type=LedgerEntryRow.EntryType.REVERSAL, amount=-200, reverses_entry_id=award.id).save()

    with pytest.raises(IntegrityError), transaction.atomic():
        entry(entry_type=LedgerEntryRow.EntryType.REVERSAL, amount=-200, reverses_entry_id=award.id).save()


def test_the_task_snapshot_selects_its_columns_and_never_writes():
    list(TaskRow.objects.all()[:1])  # every mapped column exists, or MySQL refuses the SELECT

    with pytest.raises(TypeError, match="read-only"):
        TaskRow(id="x", hashtag="#x", active=True).save()
