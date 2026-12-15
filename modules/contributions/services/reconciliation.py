"""Nightly karma reconciliation (issue 0100, ADR-004): every wallet against its ledger.

wallet.karma is the ledger's projection, so a wallet whose karma differs from its ledger sum has
drifted: something moved the wallet without an entry, or appended an entry without moving it. While
the legacy writers move onto this module (issues 0095 to 0099), drift opens a ticket; after the
cut-over it pages (11-reliability-and-observability.md, SLOs and alerts).

run_reconciliation() reads the wallets in user-id order, a batch at a time, each with its ledger sum
from a correlated subquery on idx_karma_ledger_entry_user_period. It reads only: no lock, no write.

**Drift by source.** For each drifting user it adds up the karma of the user's karma_activity_log
rows that moved the wallet (appraiser_approved TRUE, karma not 0) but have no ledger entry, by the
row's source:

- ``legacy``: rows the legacy writers wrote, expected while the user's flag is off;
- ``unattributed``: rows with no source, until the cut-over the Discord bot's direct writes;
- any other source: a submission the bot decided after it was classified, for example;
- ``unexplained``: the drift the rows don't account for.

A row has an entry when an entry names it as its submission (appraise, the backfill), or holds its
legacy key, "legacy" / "kal:<row id>" (award_direct for the legacy writers, issue 0095). A row that
last changed before the user's opening entry (issue 0094) is left out: the opening holds its karma.

**The alert.** The summary line carries ``karma_drift_users``, the number of drifting users, and
``alert``: a ticket (ALERT) until the cut-over makes drift a page. Until issue 0043 wires
OpenTelemetry, the alert counts the field in the logs (docs/runbooks/karma-reconciliation.md). How a
drift is closed is still open: adjust moves the wallet and the ledger together, so it can't.
"""

import logging
from dataclasses import dataclass, field

from django.db.models import OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from modules.contributions.data.models import KarmaActivityLogRow, LedgerEntryRow, WalletRow
from modules.contributions.domain.errors import InvalidSourceRef
from modules.contributions.domain.keys import direct_key
from modules.contributions.domain.legacy import LEGACY, LEGACY_KIND
from modules.contributions.services.backfill import OPENING_SOURCE

logger = logging.getLogger(__name__)

ALERT = "ticket"  # "page" once the cut-over is done (the cut-over epic)
UNATTRIBUTED = "unattributed"
UNEXPLAINED = "unexplained"


@dataclass(frozen=True)
class Drift:
    user_id: str
    wallet: int  # wallet.karma
    ledger: int  # the sum of the user's ledger entries
    by_source: dict[str, int] = field(default_factory=dict)  # source -> karma; empty when nothing drifts

    @property
    def drift(self) -> int:
        return self.wallet - self.ledger


@dataclass
class Reconciliation:
    checked: int = 0
    batches: int = 0
    drifting: list[Drift] = field(default_factory=list)


def _ledger_sum():
    """The ledger sum of the wallet in the outer query: user_id folds case and accents, so every
    spelling of the user's id counts, as the database matches it."""
    entries = (
        LedgerEntryRow.objects.filter(user_id=OuterRef("user_id"))
        .order_by()
        .annotate(group=Value(1))
        .values("group")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    return Coalesce(Subquery(entries), Value(0))


def run_reconciliation(*, batch_size: int = 1000) -> Reconciliation:
    """Compare every wallet with its ledger sum, log each drifting user and the summary."""
    report = Reconciliation()
    after = None
    while True:
        wallets = WalletRow.objects.order_by("user_id").annotate(ledger=_ledger_sum())
        if after is not None:
            wallets = wallets.filter(user_id__gt=after)
        batch = list(wallets.values_list("user_id", "karma", "ledger")[:batch_size])
        if not batch:
            break
        report.batches += 1
        report.checked += len(batch)
        for user_id, karma, ledger in batch:
            if karma != ledger:
                report.drifting.append(_explained(user_id, karma, ledger))
        after = batch[-1][0]
        if len(batch) < batch_size:
            break

    for drift in report.drifting:
        _log_drift(drift)
    logger.log(
        logging.WARNING if report.drifting else logging.INFO,
        "karma reconciliation: %s of %s users drift",
        len(report.drifting),
        report.checked,
        extra={"karma_drift_users": len(report.drifting), "users_checked": report.checked, "alert": ALERT},
    )
    return report


def check_user(user_id: str) -> Drift | None:
    """One user's wallet against their ledger, explained by source when they differ; None without a wallet."""
    found = WalletRow.objects.filter(user_id=user_id).annotate(ledger=_ledger_sum())
    row = found.values_list("user_id", "karma", "ledger").first()
    if row is None:
        return None
    stored, karma, ledger = row
    return _explained(stored, karma, ledger) if karma != ledger else Drift(stored, karma, ledger)


def _key(kind: str, ref: str) -> str | None:
    """direct_key(kind, ref), or None for an id that can't make a key, which no entry can hold."""
    try:
        return direct_key(kind, ref)
    except InvalidSourceRef:
        return None


def _explained(user_id: str, wallet: int, ledger: int) -> Drift:
    """The drift, with the karma of the rows without an entry by source, and what they leave."""
    rows = KarmaActivityLogRow.objects.filter(user_id=user_id, appraiser_approved=True).exclude(karma=0)
    opening_ref = _key(OPENING_SOURCE, user_id)
    if opening_ref is not None:
        opening = LedgerEntryRow.objects.filter(source=OPENING_SOURCE, source_ref=opening_ref)
        opened_at = opening.values_list("created_at", flat=True).first()
        if opened_at is not None:
            rows = rows.filter(updated_at__gte=opened_at)
    rows = list(rows.values_list("id", "source", "karma"))

    ids = [row_id for row_id, _, _ in rows]
    named = set(LedgerEntryRow.objects.filter(submission_id__in=ids).values_list("submission_id", flat=True))
    legacy_refs = {ref: row_id for row_id in ids if (ref := _key(LEGACY_KIND, row_id)) is not None}
    keyed = LedgerEntryRow.objects.filter(source=LEGACY, source_ref__in=legacy_refs)
    named |= {legacy_refs[ref] for ref in keyed.values_list("source_ref", flat=True)}

    by_source: dict[str, int] = {}
    for row_id, source, karma in rows:
        if row_id not in named:
            key = source or UNATTRIBUTED
            by_source[key] = by_source.get(key, 0) + karma
    unexplained = (wallet - ledger) - sum(by_source.values())
    if unexplained:
        by_source[UNEXPLAINED] = unexplained
    return Drift(user_id, wallet, ledger, by_source)


def _log_drift(drift: Drift) -> None:
    # The message carries everything too: LOG_FORMAT=text writes only the message, not the fields.
    logger.warning(
        "karma drift: user %s, wallet %s, ledger %s, drift %s (%s)",
        drift.user_id,
        drift.wallet,
        drift.ledger,
        drift.drift,
        ", ".join(f"{source} {karma}" for source, karma in sorted(drift.by_source.items())),
        extra={
            "drift_user_id": drift.user_id,
            "wallet_karma": drift.wallet,
            "ledger_karma": drift.ledger,
            "drift": drift.drift,
            "drift_by_source": drift.by_source,
            "alert": ALERT,
        },
    )
