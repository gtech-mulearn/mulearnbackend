# Karma reconciliation drift

**Alert:** ticket while the karma writers move onto the ledger; a page after the cut-over ([11-reliability-and-observability.md](../architecture/11-reliability-and-observability.md#slos-and-alerts)).
**Job:** `contributions.reconcile_nightly`, on the `bulk` queue at 03:15 IST (beat entry `contributions-reconcile-nightly`, issue 0100).
**Code:** `modules/contributions/services/reconciliation.py`.

## What it checks

`wallet.karma` is the ledger's projection, so every wallet must equal the sum of its user's `karma_ledger_entry` rows. Each night the job compares them. It only reads.

## The alert

The job ends with one summary log line, `karma reconciliation: N of M users drift`, with these fields:

| Field | Meaning |
|---|---|
| `karma_drift_users` | users whose wallet differs from their ledger sum |
| `users_checked` | wallets read |
| `alert` | `ticket` now; `page` after the cut-over |

Until OpenTelemetry is wired (issue 0043), the alert reads this field from the logs. Issue 0048 sets the rules up:

- **Drift:** open a ticket when the latest summary line has `karma_drift_users` above 0.
- **No run:** open a ticket when no summary line arrives for 26 hours. `manage.py schedule_heartbeats` also shows the job's last success.

## Reading a drifting user

Each drifting user gets a `karma drift` warning line with `drift_user_id`, `wallet_karma`, `ledger_karma`, `drift` (wallet minus ledger) and `drift_by_source`. To check one user again:

```sh
python manage.py contributions_reconcile --user <user id>
```

`drift_by_source` adds up the karma of the user's rows that moved the wallet but have no ledger entry. It counts only rows changed since the user's opening entry.

| Source | What it means | During the migration |
|---|---|---|
| `legacy` | a legacy backend writer moved the wallet | expected while the user's flag is off |
| `unattributed` | a row with no source: the Discord bot's direct writes | expected until the bot's cut-over |
| another source, such as `discord` | a submission the bot decided after it was classified | investigate: it shouldn't happen after the bot's appraisal switch |
| `unexplained` | drift no row accounts for: a direct wallet write, or an entry appended without moving the wallet | investigate |

## Closing a drift: open question

`adjust` moves the wallet and appends an entry of the same amount, so it can't close a drift: wallet minus ledger stays the same. Closing one needs either a ledger-only entry, like the opening, or a wallet-only correction. The module has neither yet. The owner decides which before issue 0104 turns on ledger writes. Until then, record each drift in its ticket and leave the wallet alone.
