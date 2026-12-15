"""manage.py contributions_reconcile: compare wallets with their ledger sums (issue 0100).

With --user, checks one user and explains any drift by source. Without it, runs the nightly check
over every wallet and lists the users who drift. It only reads (services/reconciliation.py).
"""

from django.core.management.base import BaseCommand, CommandError

from modules.contributions.management.options import whole_number
from modules.contributions.services.reconciliation import Drift, check_user, run_reconciliation


def describe(drift: Drift) -> list[str]:
    lines = [f"{drift.user_id}: wallet {drift.wallet}, ledger {drift.ledger}, drift {drift.drift}"]
    for source, karma in sorted(drift.by_source.items()):
        lines.append(f"  {source:<14} {karma:>12}")
    return lines


class Command(BaseCommand):
    help = "Compare wallets with their ledger sums, and explain any drift by source. Only reads."

    def add_arguments(self, parser):
        parser.add_argument("--user", default=None, help="Check this user only.")
        parser.add_argument("--batch", type=whole_number(1, 5000), default=1000, help="Wallets per batch, 1 to 5000.")

    def handle(self, *args, user, batch, **options):
        if user is not None:
            drift = check_user(user)
            if drift is None:
                raise CommandError(f"User {user} has no wallet.")
            for line in describe(drift):
                self.stdout.write(line)
            if not drift.drift:
                self.stdout.write("No drift.")
            return
        report = run_reconciliation(batch_size=batch)
        self.stdout.write(f"Checked {report.checked} wallets: {len(report.drifting)} drift.")
        for drift in report.drifting:
            for line in describe(drift):
                self.stdout.write(line)
