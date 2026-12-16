"""This module's flags (issue 0074, ADR-031): declared here, set with manage.py flag set."""

from datetime import date

from building_blocks import flags

# Legacy karma writers move their wallet changes onto the ledger for the users it is on for
# (issue 0095, services/legacy_karma.py). Off until in-app submission replaces the Discord bot
# (decision 1); issue 0104 turns it on in production.
LEDGER_WRITES = flags.declare(
    "contributions.ledger_writes", kind="release", owner="contributions", expires=date(2027, 6, 30), default=False
)
