"""The contributions models' own rules (issue 0081). Parity with the schema is tests/schema/."""

import pytest

from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.domain.ledger import EntryType
from modules.contributions.domain.submission import Status


def test_the_wallet_never_maps_the_frozen_coin_column():
    assert "coin" not in {field.column for field in WalletRow._meta.concrete_fields}


def test_a_ledger_entry_is_never_deleted():
    with pytest.raises(TypeError, match="never deleted"):
        LedgerEntryRow(id=1).delete()


def test_a_saved_ledger_entry_is_never_edited():
    entry = LedgerEntryRow(id=1)
    entry._state.adding = False

    with pytest.raises(TypeError, match="never edited"):
        entry.save()


def test_the_ledger_refuses_bulk_edits_and_deletes():
    entries = LedgerEntryRow.objects.filter(id=1)

    # Each raises before it builds a query, so no database is needed.
    with pytest.raises(TypeError, match="never edited"):
        entries.update(amount=0)
    with pytest.raises(TypeError, match="never edited"):
        LedgerEntryRow.objects.bulk_update([LedgerEntryRow(id=1, amount=0)], ["amount"])
    with pytest.raises(TypeError, match="never deleted"):
        entries.delete()


def test_a_bulk_insert_never_upserts_over_an_entry():
    # ON DUPLICATE KEY UPDATE would rewrite the entry holding the key; raises before any query.
    with pytest.raises(TypeError, match="never edited"):
        LedgerEntryRow.objects.bulk_create(
            [LedgerEntryRow(source="test", source_ref="test:1", amount=0)],
            update_conflicts=True,
            update_fields=["amount"],
            unique_fields=["source", "source_ref"],
        )


def test_the_domain_states_are_the_columns_values():
    # The domain is framework-free, so it declares its own enums; the parity test checks the models'.
    assert [status.value for status in Status] == KarmaActivityLogRow.Status.values
    assert [entry_type.value for entry_type in EntryType] == LedgerEntryRow.EntryType.values
