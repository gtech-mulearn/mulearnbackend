"""Registers this module's models: Django imports an app's models.py at startup.

The models live in data/models.py. Import each one here, or the app registry, and so the
parity test, sees it only once something else happens to import it."""

from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.data.task_snapshot import TaskRow

__all__ = ["KarmaActivityLogRow", "LedgerEntryRow", "TaskRow", "WalletRow"]
