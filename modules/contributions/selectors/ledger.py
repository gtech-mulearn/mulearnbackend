"""Balances and ledger entries (issue 0087). Each returns DTOs and runs a fixed number of queries,
whatever the page size."""

from django.db.models import Sum

from modules.contributions.contracts import BalanceDTO, EntryDTO, EntryPage
from modules.contributions.data.models import LedgerEntryRow, WalletRow
from modules.contributions.selectors.paging import invalid_cursor, page_size


def get_balances(user_ids: list[str]) -> dict[str, BalanceDTO]:
    """Each user's karma from wallet.karma, keyed by user id. One query for any number of users."""
    wanted = set(user_ids)
    found = {
        user_id: BalanceDTO(user_id, karma, updated_at)
        for user_id, karma, updated_at in WalletRow.objects.filter(user_id__in=wanted).values_list(
            "user_id", "karma", "karma_last_updated_at"
        )
    }
    return {user_id: found.get(user_id, BalanceDTO(user_id, 0, None)) for user_id in wanted}


def get_balance(user_id: str) -> BalanceDTO:
    """The user's karma from wallet.karma."""
    return get_balances([user_id])[user_id]


def ledger_balance(user_id: str) -> int:
    """The sum of the user's ledger entries, which reconciliation compares with wallet.karma."""
    return LedgerEntryRow.objects.filter(user_id=user_id).aggregate(total=Sum("amount"))["total"] or 0


ENTRY_FIELDS = ("entry_uuid", "entry_type", "amount", "period", "submission_id", "reason", "created_at")


def list_entries(user_id: str, cursor: str | None = None, limit: int = 50) -> EntryPage:
    """The user's entries, newest first: keyset on the row id, descending.

    ``cursor`` is the entry_uuid ending the previous page. It is one of this user's entries, or the
    cursor is refused (validation_error): the row id stays inside the module."""
    limit = page_size(limit)
    entries = LedgerEntryRow.objects.filter(user_id=user_id)
    if cursor is not None:
        before = LedgerEntryRow.objects.filter(user_id=user_id, entry_uuid=cursor).values_list("id", flat=True)
        before = before.first()
        if before is None:
            raise invalid_cursor()
        entries = entries.filter(id__lt=before)
    rows = list(entries.order_by("-id").values_list(*ENTRY_FIELDS)[: limit + 1])
    page = tuple(EntryDTO(*row) for row in rows[:limit])
    return EntryPage(page, page[-1].entry_uuid if len(rows) > limit else None)
