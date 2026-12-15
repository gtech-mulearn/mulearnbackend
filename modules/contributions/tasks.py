"""Celery tasks and event consumers: one line each, calling services."""

from building_blocks.scheduling import scheduled
from building_blocks.tasks import mu_task
from modules.contributions.services import reconciliation


# Read-only, so safe to run twice at once (building_blocks/scheduling.py): idempotent.
@mu_task("bulk", idempotent=True, name="contributions.reconcile_nightly")
@scheduled("contributions-reconcile-nightly")
def reconcile_nightly() -> int:
    """Every wallet against its ledger, nightly (issue 0100). Returns how many users drift."""
    return len(reconciliation.run_reconciliation().drifting)
