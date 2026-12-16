# `contributions`

**Status:** the module exists (issue 0081) with its models, the submission rules (issues 0082, 0083), the command that classifies existing karma rows (issue 0093), its queries and the `contributions.appraise` policy (issue 0087), and its commands: `record_submission` and `peer_approve` (issue 0084), `appraise`, `reverse_award` and `award_direct` (issue 0085), and `penalize` and `adjust` (issue 0086). `utils/karma.py`'s `add_karma` and `remove_karma` keep the ledger in step through `record_legacy_awards`, which follows the flag `contributions.ledger_writes`, and `remove_legacy_awards`, which follows the ledger (issue 0095). No endpoint calls the other commands yet, so its tables are still written by the legacy code listed below, through the legacy `db/` app's models.

## Models

`modules/contributions/data/models.py`, `managed = False`, checked against the schema by the parity test. Other modules' rows are id columns, never `ForeignKey`s.

- `KarmaActivityLogRow` (`karma_activity_log`): the columns the module uses and issue 0080's `source`, `source_ref`, `status` and `award_generation`.
- `WalletRow` (`wallet`): `id`, `user_id`, `karma`, `karma_last_updated_at` and `updated_at`. It never maps `coin`, which is frozen, and only updates `karma`: signup creates wallets.
- `LedgerEntryRow` (`karma_ledger_entry`): append-only. An instance's `save()` only inserts and its `delete()` raises; its manager refuses `update()`, `bulk_update()`, `delete()` and a `bulk_create()` upsert (`update_conflicts=True`).

**A transitional read.** `data/task_snapshot.py` maps `task_list` read-only as `TaskRow`: `id`, `hashtag`, `karma`, `bonus_time`, `bonus_karma`, `variable_karma`, `ig_id`, `org_id`, `active` and `is_deleted`. `save()` and `delete()` raise, and so do its manager's `update()`, `bulk_create()`, `bulk_update()` and `delete()`. `task_list` belongs to `learning`, which doesn't exist yet. The read is listed under `[reads]` in `tests/architecture/allowlists/legacy_writers.toml`, and `tests/architecture/test_legacy_reads.py` checks it can't write. It goes when `learning.public` offers a task snapshot.

## Purpose

Record submissions of work from every channel (dashboard, app, Discord, partners). It handles peer approval and appraisal. It is the only place that awards, reverses, penalises or adjusts karma, through an append-only ledger with `wallet.karma` as its projection. It also runs reconciliation ([ADR-004](../adr/ADR-004-karma-ledger.md), [ADR-018](../adr/ADR-018-channel-agnostic-contributions.md)).

## Kind

**Core.** Karma correctness is the product.

## Tables it owns

- `karma_activity_log`: submissions. It gains `source`, `source_ref`, `status` and `award_generation` (issue 0080).
- `karma_ledger_entry`: new, append-only ([06-data-and-schema.md](../06-data-and-schema.md#the-karma-ledger)).
- `wallet`: **the karma column only.** `wallet.coin` is frozen ([ADR-054](../adr/ADR-054-mucoin-external-consumer.md)).

## Who writes these tables today

`tests/architecture/test_legacy_writers.py` scans the backend (`tests/architecture/legacy_writers_scan.py`) and fails when it finds a write to `karma_activity_log` or `wallet`, outside this module, in a function that isn't listed in the `[writers]` section of `tests/architecture/allowlists/legacy_writers.toml`, or when a listed one no longer writes. It finds the writes its docstring describes; a reviewer still reads for the ones it names as out of reach. Issues 0096–0099 move the rest and remove their entries.

| Writer (file :: function) | Tables | Moves in |
|---|---|---|
| `api/dashboard/lc/dash_lc_serializer.py` :: `MeetRecordsCreateEditDeleteSerializer.create` | both | 0096 |
| `api/dashboard/lc/dash_lc_view.py` :: `CircleMeetJoinAPI.post` | both | 0096 |
| `api/dashboard/lc/dash_lc_view.py` :: `CircleMeetVerifyAPI.post` | `karma_activity_log` | 0096 |
| `utils/intern_karma.py` :: `_revoke_legacy_log` | `karma_activity_log` | 0097 |
| `utils/karma.py` :: `change_wallet_karma` (intern karma's wallet write) | `wallet` | 0097 |
| `api/dashboard/profile/profile_serializer.py` :: `LinkSocials.update.create_karma_activity_log` | both | 0098 |
| `api/register/serializers.py` :: `UserSerializer.create` | `wallet` | 0099 |
| `utils/karma.py` :: `add_karma`, `remove_karma` | both: the karma rows, and the wallets the ledger doesn't move | routed (0095) |
| `api/dashboard/referral/referral_view.py` :: `Referral.post` | `wallet`: meant to change `coin` only, which is frozen ([ADR-054](../adr/ADR-054-mucoin-external-consumer.md)), but it saves the whole row it read, so it can write back a karma value another request changed meanwhile, until issue 0099 narrows the save to `coin` | stays |

The Discord bot writes both tables with SQL of its own until it moves to the internal API (issue 0103).

## Invariants

- **One submission per source reference.** Only an appraiser decides, and nobody approves their own submission.
- **A replayed reaction or retried request changes nothing:** the state machine plus `UNIQUE(source, source_ref)`.
- **The balance equals the sum of ledger entries.** Awards and adjustments never take it below zero: a negative `adjustment` that would is refused. Penalties may, and so may a reversal, which is never refused because of the balance (ADR-004): reversing an award that a penalty or a negative adjustment has already spent leaves the balance below zero.
- **Entries are never edited or deleted.** Removing a submission writes a reversal.
- **Lock order:** submission row, then wallet row, then ledger rows, in every command.

## Submission states

`domain/submission.py` holds the rules (issue 0082); the commands lock the submission row, ask it, and write what it decides.

```mermaid
stateDiagram-v2
  [*] --> submitted: record
  submitted --> peer_approved: peer_approve
  submitted --> approved: approve (award)
  peer_approved --> approved: approve (award)
  submitted --> rejected: reject
  peer_approved --> rejected: reject
  approved --> reversed: reverse_award
  reversed --> approved: approve (re-award, next generation)
```

- **Generations.** `award_generation` counts a submission's awards: 0 until the first approval. An appraiser names the generation they mean to decide (`expected_generation`): the next one, `award_generation + 1`, while the submission waits or after a reversal, and the current one once it is approved. Any other generation is stale (`contributions.stale_generation`), so an approval delayed past a reversal never re-awards.
- **Replays.** Repeating a decision that already took effect changes nothing and publishes nothing. Reversing an entry twice is refused (`contributions.already_reversed`).
- **Nobody decides their own submission**, whatever their roles (`contributions.self_approval_not_allowed`).
- **A rejection is final.** Generations count awards, so a rejection leaves the generation where it was, and an approval delayed past a rejection couldn't be told from a change of mind. Undoing a rejection would need its own transition, such as an admin reopening the submission.
- **A peer approval** only advises the appraiser, and only before the appraiser decides.

## Commands

`services/commands.py`. Each is a `@command`: one transaction, which locks the submission row, then the wallet row, then reads the ledger under them, and publishes its events through the outbox. Each calls `require()` before it changes anything, and a replay writes and publishes nothing and returns `created=False`. `award_direct` takes no principal: only system code calls it.

- **`record_submission`** needs `contributions.record_submission`, which every member holds (see *Decisions*). It is idempotent on `(source, source_ref)`: the same reference again returns its submission if it is the same member's submission of the same task, and is refused (`contributions.source_ref_taken`) otherwise. A submission starts `submitted` with karma 0, as the bot records one; its karma is set when it is approved. A reference whose key a system award already holds in the ledger is refused too. A Discord reference must name its message and the task submitted, and the message id goes in `task_message_id`. A task that is inactive, deleted or unknown takes no submission (`contributions.task_not_available`), and its id must match exactly: `task_list.id` folds case, a reference doesn't. A proof is an http or https link of at most 500 characters, or none. Two requests that race on one reference end with one submission: the loser's insert hits the UNIQUE key, and a locking read returns the winner's row.
- **`peer_approve`** needs `contributions.peer_approve`, which every member holds, and refuses one's own submission. It locks the submission row first.
- **`appraise`** needs `contributions.appraise` for the submission's task: a verified Appraiser grant, global or for the task's interest group. A principal with no Appraiser grant is refused before any row is read. `decision` is `approve` or `reject`.
  - **An approval** appends an `award` entry keyed with `award_key`, in the period of the day it is made (`clock.period_key`), with the task's organization and interest group, and adds it to `wallet.karma` with `F()`. The amount is the bot's: the task's karma, plus its `bonus_karma` when the submission was made before `bonus_time`; for a `variable_karma` task the appraiser gives the amount, and for any other task none (`contributions.invalid_amount`). An approval that would award nothing is refused. It publishes `SubmissionApproved` and `KarmaAwarded`.
  - **A rejection** writes no entry, and publishes `SubmissionRejected`.
- **`reverse_award`** needs `contributions.reverse`, a global Admins grant, and a reason of 1 to 255 characters. It reverses an `award` or an `adjustment`, named by its `entry_uuid`, once: it appends a `reversal` entry keyed `reversal:<entry number>` that takes the amount back, even below zero. The reversal carries the reversed entry's period, organization and interest group, so the month the award counted in loses it, as it does when the bot sets the row's karma to 0. A submission's award leaves the submission `reversed`, open to a re-award at the next generation. Nobody reverses an entry on their own account (`contributions.self_adjustment_not_allowed`): undoing a cut to one's own balance would be adjusting it oneself. It publishes `KarmaReversed`.
- **`award_direct`** is a system award with no submission, keyed with `keys.direct_key`, `<kind>:<ref>[:<ref>…]`: `voucher:<id>`, or `kal:<id>` under the `legacy` source for `add_karma` (issue 0095). The `reversal` source is kept for reversals. It is idempotent on the key: the same award again returns its entry, and a key held by another award, or with another member or amount, is refused (`contributions.source_ref_taken`). It publishes `KarmaAwarded`.
- **A submission's award key is its own.** Its first award's key is its reference, the same `(source, source_ref)`. So `record_submission` refuses a reference whose key a system award already holds, and `appraise` refuses (`contributions.source_ref_taken`, nothing written) when a system award took the key after the submission was recorded.
- **`penalize`** needs `contributions.penalize`, a global `Discord Moderator` or `Admins` grant, and a reason. It appends a negative `penalty` entry, which may take the balance below zero, and publishes `KarmaPenalized`. A penalty is never reversed; another admin corrects a wrong one with `adjust`.
- **`adjust`** needs `contributions.adjust`, a global `Admins` grant, and a reason, and never changes one's own balance (`contributions.self_adjustment_not_allowed`). It appends an `adjustment` entry of `delta`, up or down; one that would take the balance below zero is refused (`contributions.adjustment_below_zero`). It publishes `KarmaAdjusted`.
- **Penalties and adjustments are keyed by their caller.** Each takes a `source_ref`, `<kind>:<ref>[:<ref>…]` (`keys.direct_key`), under the source `penalty` or `adjustment`: one key per penalty, such as `discord:<message id>:<member id>`, or per correction, such as `admin:<request id>`. The same call again returns its entry, and the key used otherwise is refused (`contributions.source_ref_taken`). A replay is answered before the balance is checked, so a repeated adjustment to zero returns its entry.
- **Ledger events** carry the entry: `user_id`, `amount`, `entry_id`, `period`, and its attribution `org_id` and `ig_id` (`KarmaAwarded` and `KarmaReversed` add `submission_id`, and `KarmaReversed` `reversed_entry_id`). The subject is `karma_entry:<entry_id>`.
- **A member is their wallet's stored id.** `wallet.user_id` folds case and accents (`utf8mb4_0900_ai_ci`), so another spelling of a user id finds the same wallet. Commands store and compare `wallet.user_id`, read under the wallet lock, never the id they were given; otherwise an admin could pass `A1B2…` or `á1b2…` for their own id and adjust their own balance.
- **Wallets.** `wallet.karma` is the ledger's sum, changed with `F()` under the wallet's row lock, in the transaction that appends the entry. A member without a wallet can't be awarded (`contributions.wallet_missing`): signup opens one, and issue 0099 moves opening one here.
- **The legacy flags stay in step.** Until the legacy readers move, the dashboard and the bot read a submission's state from `peer_approved`, `appraiser_approved` and `karma`, so a command that changes `status` writes them as the bot would. A peer approval sets `peer_approved` TRUE. An approval sets `appraiser_approved` TRUE and `karma` to the award. A reversal sets `appraiser_approved` back to NULL and `karma` to 0, as the bot's reversal does. A rejection, which the bot never makes, sets `appraiser_approved` FALSE. Each records its actor in the matching `*_by` column.
- **No command decides what the bot decided.** A submission whose `status` waits (`submitted`, `peer_approved`, or `reversed` and open to a re-award) but whose `appraiser_approved` is TRUE was approved by the bot after it was classified. Commands refuse to change it (`contributions.invalid_transition`), after the state machine's own checks, and an unclassified row (`status` NULL) too: the bot still decides those. In the same way, `reverse_award` refuses an award whose submission's `appraiser_approved` is no longer TRUE: the bot has reversed it and taken the karma back already.

## Classifying the existing rows

`manage.py contributions_classify` (issue 0093) gives each `karma_activity_log` row that has no `source` its `source`, `source_ref`, `status` and `award_generation`: the first step of the backfill (issue 0094). `domain/legacy.py` holds the mapping and `services/classify.py` the batches.

- **Reference.** A row the Discord bot recorded is `discord` / `discord:<message id>:<task id>`: the bot records a skip-level submission as a row per task of one message, and each is a submission of its own. Every other row is `legacy` / `kal:<id>`, the key issue 0095's `add_karma` gives it in the ledger. `task_message_id` counts as a message only when it is a Discord snowflake. `add_karma` writes `none`, learning circles write `AUTO_APPROVED`, intern karma writes the intern task's id, and the bot's retired flagging karma wrote `fl-<message id>`.
- **Status.** The legacy flags are tri-state, and only TRUE is a decision. `appraiser_approved` TRUE is `approved` (generation 1), or `rejected` when the karma is negative: that is the bot's negative-karma penalty, which awarded nothing and is never reopened. Otherwise the row waits: `peer_approved` after a peer's approval, else `submitted`. A peer's red flag (`peer_approved` FALSE) can be taken off, and the moderators' dashboard counts `appraiser_approved` FALSE as pending, so FALSE waits too.
- **Collisions are reported, never written.** `(source, source_ref)` is UNIQUE, and one message has two rows for one task when the bot recorded it twice. All the rows of a colliding reference stay unclassified, and the report groups them by kind: duplicate rows of one member, or rows of different members.
- **A dry run by default** (`--no-dry-run` writes). Rows are read in id order, `--batch` at a time (5,000; at most 10,000). Each batch is one transaction that locks its rows and commits before the next, and each prints the id to resume after (`--after-id`). A classified row is never changed again, because from then on the state machine owns it, so a second run writes nothing.

## Backfilling the ledger

`manage.py contributions_backfill` (issue 0094) starts the ledger out equal to the wallets, after `contributions_classify`. `services/backfill.py` holds it. For each user with a wallet, in user-id order, it appends:

- an `award` entry for each classified `approved` row with karma above zero whose award the ledger doesn't hold yet, keyed as `appraise` keys it, `award_key(source_ref, award_generation)`;
- a `penalty` entry for each row the classifier made `rejected` because its karma is negative. That legacy penalty took the karma from the wallet; without its entry, every penalized user's opening would come out negative. It is keyed with the row's own reference, which no award can take, as a rejection is final;
- one `opening` entry, `opening` / `opening:<user id>`, equal to `wallet.karma` minus the user's ledger sum with those entries, so the sum equals the balance exactly. It is the karma no row explains: rows the classifier left out, intern karma, and changes no row records.

More rules:

- **Months.** An award or penalty carries its row's IST month, from `created_at` as the legacy monthly board counts it, and its task's organization and interest group. An opening carries the month the backfill ran. Its karma was earned in no month the ledger knows, so period totals (Phase 6) leave `opening` entries out.
- **One transaction per user,** which first locks the wallet, as every command does before it appends an entry. An award or reversal that comes during it waits, and lands after the opening. Entries the ledger already holds, written by `appraise` or a system award, count toward the opening.
- **Held for review.** A user whose opening would be below zero gets no entries and is listed with the numbers (see *Decisions*). So is a user whose row's key another member's entry holds.
- **Idempotent.** A user with an opening entry is left alone, so a second run writes nothing. Drift that appears later is never closed by changing the opening (see *Reconciliation*). The backfill moves no balance and publishes no event: its entries describe karma already in the wallets.
- **Dry run and batches.** It is a dry run by default (`--no-dry-run` writes). It reads `--batch` wallets at a time (1,000; at most 5,000); `--after-user-id` resumes and `--max-batches` stops early. Before each batch it reads `Threads_running`. Above `--max-threads-running` (25) it pauses 30 seconds, and after three pauses in a row it stops and prints the user id to resume after.

## The legacy karma helpers (issue 0095)

`utils/karma.py`'s `add_karma` and `remove_karma` still write their `karma_activity_log` rows. `services/legacy_karma.py` keeps the ledger in step with them, so a row's karma moves a wallet through the ledger or the legacy way, never both. The flag `contributions.ledger_writes` (`flags.py`: `release`, default off, expiring 2027-06-30) decides, per user, which way an award goes.

- **`record_legacy_awards(row_ids, reason)`**, which `add_karma` calls after writing its rows, marks each unmarked row as the classifier would (issue 0093): `legacy` / `kal:<id>`, `approved` at generation 1 (`rejected` for negative karma), whatever the flag. Then, for each approved row with karma above 0 whose user has a wallet and has the flag on, it appends the award under that key through the append `award_direct` uses, which moves the wallet. The award names the row as its submission, as the backfill's do, and is attributed to the row's task's organization and interest group; a backfilled award of the same row is the same award, so nothing is added twice. It answers the rows it awarded, and `add_karma` moves the other users' wallets as before. A row with karma 0 gets no award (see *Decisions*). A user without a wallet is left to the legacy path, which skips them in a list and fails for a single user, as it did before.
- **`remove_legacy_awards(removed, removed_by, reason)`**, which `remove_karma` calls after deleting its rows with the `(user id, row id)` pairs it deleted, follows the ledger, not the flag. For each deleted row whose award the ledger holds, by the row's legacy key or naming the row as its submission (a backfilled, appraised or bot row), it appends a reversal (`reversal:<entry number>`, the entry's amount, submission, period and attribution, `created_by` the remover) and publishes `KarmaReversed`. An award already reversed, by an admin or an earlier call, moves nothing more. It answers the rows the ledger holds an award for, and `remove_karma` debits the others the legacy way. So a user whose flag changed between an award and its removal is debited once, the way they were credited.
- **A system reversal, not `reverse_award`.** `remove_karma`'s callers are a member withdrawing their own attendance report and the meeting's creator withdrawing the meeting report; neither holds `contributions.reverse`, which `reverse_award` needs.
- **The amount.** `remove_karma` debits the amount its caller gives, and the ledger reverses the amount it awarded. Callers give the same constant to both helpers, so the two agree.
- **One transaction each.** `add_karma` writes its rows, their marks, the ledger's awards and the legacy credit in one transaction (three of its four callers open none), so a backfill never sees a marked row whose credit hasn't committed, and a failure leaves no row behind; the single-user path also locks the wallet it saves whole. `remove_karma` deletes and debits in one. Both are listed in `tests/architecture/allowlists/legacy_tx_callers.toml` until `utils/karma.py` moves: the commands join the transaction, without a deadlock retry.
- **Negative karma.** Every caller passes a positive constant. A negative row would be marked `rejected` and get no entry; if the backfill had made it a penalty, `remove_karma` would credit it back the legacy way and leave the penalty, since the removal reverses awards only.
- **An admin's reversal.** Since the award names its row, `reverse_award` on it sets the row `reversed` with karma 0, as for any submission; `remove_karma` later deletes the row and moves nothing more.
- **Locks.** Both commands lock every wallet of the call, in user order, before they decide anything, then the ledger: `record_legacy_awards` after reading its rows `FOR UPDATE` (and no wallet at all when the flag is off for each of its users, as `add_karma` locked none), `remove_legacy_awards` first. So an award and a concurrent backfill of the same user wait for each other instead of both deciding on what they read.

**Deploy prerequisite.** alter-2.00 (the karma row's classifier columns and `karma_ledger_entry`) must be applied before 0095 is deployed, even with the flag off: every `add_karma` marks its rows and every `remove_karma` reads the ledger. `SCHEMA_CHECK` warns by default, so a missing alter would show as errors on the learning-circle karma actions, not at start-up.

**Rollout order.** The flag is off in production until the cut-over (issue 0104). Once 0095 is deployed, every row `add_karma` writes is marked, so run `contributions_classify` again before `contributions_backfill`: a row written in between would otherwise go into its user's opening, and its later removal would drift the ledger. Run the backfill in production only at the cut-over, as the flag goes on: after it, a removal reverses the backfilled award even with the flag off, which keeps wallet and ledger together, but each `add_karma` with the flag off moves the wallet without an entry, and reconciliation reports it.

## Reconciliation

`contributions.reconcile_nightly` (issue 0100) runs on the `bulk` queue at 03:15 IST, and `manage.py contributions_reconcile [--user <id>]` runs the same check by hand. `services/reconciliation.py` holds it. It reads every wallet in user-id order, with its ledger sum from a correlated subquery on `idx_karma_ledger_entry_user_period`, and only reads.

- **Drift by source.** For each user whose wallet differs from their ledger sum, it adds up the karma of the rows that moved the wallet (`appraiser_approved` TRUE, karma not 0) but have no entry, by the row's `source`. Rows with no source are `unattributed`, and the rest of the drift is `unexplained`. A row has an entry when an entry names it as its submission, or holds its legacy key `legacy` / `kal:<id>`. Rows last changed before the user's opening entry are left out, because the opening holds their karma.
- **The alert.** Each drifting user is a warning log line whose message names the user, both balances and the sources, so `LOG_FORMAT=text` keeps them. The summary line's message gives the count, and with `LOG_FORMAT=json` it also carries `karma_drift_users` and `alert` (`ticket` until the cut-over). Until issue 0043 wires OpenTelemetry, the alert reads the summary line from the logs ([runbook](../../runbooks/karma-reconciliation.md)).
- **Closing a drift is an open question.** `adjust` moves the wallet and the ledger together, so it can't close one. The owner decides between a ledger-only entry and a wallet-only correction before issue 0104.

## Public API (public.py)

| Commands | Queries |
|---|---|
| `record_submission(principal, task_id, source, source_ref, proof)` | `get_balance(user_id)`, `get_balances(user_ids)` |
| `peer_approve(principal, submission_id)` | `ledger_balance(user_id)` |
| `appraise(principal, submission_id, expected_generation, decision, amount)` | `list_entries(user_id, cursor, limit)` |
| `reverse_award(principal, entry_id, reason)` | `appraisal_queue(principal, cursor, limit)` |
| `penalize(principal, user_id, amount, reason, source_ref)` | `submission_status(submission_id)` |
| `adjust(principal, user_id, delta, reason, source_ref)` | `task_id_for_hashtag(hashtag)` |
| `award_direct(source, source_ref, user_id, amount, reason)` (system sources) | |
| `record_legacy_awards(row_ids, reason)`, `remove_legacy_awards(removed, removed_by, reason)` (`utils/karma.py` only, issue 0095) | |

DTOs and events are defined in `contracts.py`. The queries exist (issue 0087, `selectors/`), and so do the commands: `record_submission` and `peer_approve` (issue 0084), `appraise`, `reverse_award` and `award_direct` (issue 0085), and `penalize` and `adjust` (issue 0086).

- **Pages** hold 1 to 100 rows, keyset-paginated, and each query runs the same number of statements at any page size. A cursor is a public reference: `list_entries` pages by the last entry's `entry_uuid` (the row's number never leaves the module), and `appraisal_queue` by the last submission's id. A cursor must be one the caller could have been given, one of their own entries or a submission in their appraisal scope that isn't theirs; any other is refused (`validation_error`).
- **`appraisal_queue`** lists `submitted` and `peer_approved` submissions oldest first, never the appraiser's own and never one the bot has approved (`appraiser_approved` TRUE). Its scope is `contributions.appraise` (`policies.py`): a verified global Appraiser grant covers every submission, an interest-group one the submissions for its group's tasks. Each status is read on its own along `idx_karma_activity_log_status_created`, so MySQL stops at the page size instead of sorting every pending row.
- **`get_balance`** reads `wallet.karma`; a user with no wallet has 0. **`ledger_balance`** sums the ledger, for reconciliation.
- **`task_id_for_hashtag`** matches like the Discord bot does, regardless of case, among active tasks; an exact-case match wins, then the lowest id.

## Internal API (for the Discord bot)

Routes under `/api/v1/internal/contributions/`, in `api/internal_views.py` (issue 0091). The bot moves its karma writes onto them one command at a time (issue 0103), so its karma rules end up here.

- **Who may call.** A service client holding the scope `contributions.write`, acting for the member it names in `X-Act-As-Discord-Id`, which needs the client's `discord_member` capability ([building_blocks](building_blocks.md#service-clients)). Every route needs a member: without the header a call gets 400 `identity_access.act_as_required`. That member's grants decide, as in the app: any member submits and peer-approves, an appraisal needs an Appraiser, a reversal an admin, a penalty a Discord Moderator or an admin (*Commands* above).
- **Dry runs.** With `X-Dry-Run: true` a call runs in a transaction that is always rolled back: no row, no outbox event, no wallet change. It answers as the real call would, with `X-Dry-Run: true` in the response; the ids in it name rows that don't exist. The bot's shadow mode uses this.
- **Retries.** Every call can be repeated. A command repeated after it took effect writes nothing and answers `"created": false`, with 200 where the first call answered 201. A reversal repeated answers 409 `contributions.already_reversed`. A submission repeated after its task closed answers 422 `contributions.task_not_available`, because the task is found by hashtag among live tasks.
- **Bodies** are JSON with camelCase keys. An unknown key is ignored and logged. Discord ids are strings of digits (a JSON number above 2^53 loses digits in JavaScript). Answers are in the standard envelope; only its `response` is shown below. The OpenAPI schema documents every route under the Internal tag (`@extend_schema`, with the `*Response` serializers in `api/serializers.py`); `tests/api/test_internal_api_schema.py` checks it against the bodies the views build.

| Route | Body | Calls | Answer |
|---|---|---|---|
| `POST submissions/` | `hashtag`, `discordMessageId`, `proof` (a link; optional) | `record_submission`, source `discord`, reference `discord:<message id>:<task id>` | 201, or 200 on a retry: the submission |
| `POST submissions/<submission id>/peer-approve/` | none | `peer_approve` | 200: the submission |
| `POST submissions/<submission id>/appraise/` | `decision` (`approve` or `reject`), `expectedGeneration`, `amount` (a variable-karma task's only) | `appraise` | 200: the submission and its award |
| `POST entries/<entry id>/reverse/` | `reason` | `reverse_award` | 200: the reversal |
| `POST penalties/` | `discordUserId`, `amount`, `reason`, `discordMessageId` | `penalize`, reference `discord:<message id>:<member's user id>` | 201, or 200 on a retry: the entry |
| `GET tasks/by-hashtag/<hashtag>/` | none | `task_by_hashtag` | 200: the task |

- **`POST submissions/`** records one submission per task a message submits: a skip-level message calls once per task, each with its own hashtag. The hashtag matches as `task_id_for_hashtag` does (*Public API* above), among live tasks; none matching is 422 `contributions.task_not_available`. A blank proof is none: a Discord message is its own proof.

  ```http
  POST /api/v1/internal/contributions/submissions/
  Authorization: Service discord-bot:<secret>
  X-Act-As-Discord-Id: 1012345678901234567
  Content-Type: application/json

  {"hashtag": "#cyber-1", "discordMessageId": "1187654321098765432"}
  ```

  ```json
  {"submissionId": "0193b4c6-5e2a-7c1d-9f30-2a4b6c8d0e1f", "status": "submitted", "awardGeneration": 0, "created": true}
  ```

- **`POST submissions/<submission id>/peer-approve/`**, as another member: `{"submissionId": "…", "status": "peer_approved", "awardGeneration": 0, "created": true}`.
- **`POST submissions/<submission id>/appraise/`**, as an appraiser. `expectedGeneration` is the generation being decided: 1 for a first award, one more after each reversal. A stale one is 409 `contributions.stale_generation`.

  ```json
  {"decision": "approve", "expectedGeneration": 1}
  ```

  ```json
  {"submissionId": "0193b4c6-…", "status": "approved", "awardGeneration": 1, "entryId": "0193b4d0-…", "amount": 200, "created": true}
  ```

  A rejection answers `"status": "rejected"`, `"entryId": null` and `"amount": 0`.
- **`POST entries/<entry id>/reverse/`**, as an admin, with `{"reason": "Awarded twice"}`. The entry id is an award's or an adjustment's `entryId`. Answer: `{"entryId": "0193b4e2-…", "reversedEntryId": "0193b4d0-…", "amount": -200}`.
- **`POST penalties/`**, as a Discord Moderator or an admin. `amount` is the karma taken, above zero; the entry is negative. A message that penalises several members calls once per member. A target with no active member is 404 `identity_access.member_not_linked`.

  ```json
  {"discordUserId": "1023456789012345678", "amount": 50, "reason": "Spam", "discordMessageId": "1187654321098765433"}
  ```

  ```json
  {"entryId": "0193b4f1-…", "amount": -50, "created": true}
  ```

- **`GET tasks/by-hashtag/<hashtag>/`**, the hashtag percent-encoded (`%23cyber-1`). It matches as `POST submissions/` does; none matching is 404 `contributions.task_not_found`. `bonusTime` is RFC 3339 UTC or null.

  ```json
  {"taskId": "6f0c…", "hashtag": "#cyber-1", "karma": 200, "bonusKarma": 0, "bonusTime": null, "variableKarma": false, "igId": "1d2e…", "orgId": null}
  ```

| Status | Code | When |
|---|---|---|
| 400 | `identity_access.act_as_required` | no member named |
| 400 | `platform.invalid_dry_run` | `X-Dry-Run` is neither `true` nor `false` (nothing is written either way) |
| 400 | `validation_error` | a field is missing or malformed: `message.fields` names it |
| 400 | `contributions.invalid_decision`, `invalid_amount`, `invalid_reason`, `invalid_proof` | the command refuses a value |
| 403 | `identity_access.scope_missing`, `identity_access.act_as_refused` | the client may not make the call |
| 403 | `identity_access.forbidden`, `contributions.self_approval_not_allowed`, `contributions.self_adjustment_not_allowed` | the member may not |
| 404 | `identity_access.member_not_linked` | no active member has the Discord id: the caller's, or a penalty's target |
| 404 | `contributions.submission_not_found`, `entry_not_found`, `task_not_found` | nothing to act on |
| 409 | `contributions.stale_generation`, `invalid_transition`, `already_reversed`, `source_ref_taken`, `wallet_missing` | the state doesn't allow it |
| 422 | `contributions.task_not_available`, `not_reversible` | the task takes no submission, or the entry can't be reversed |

## Events

| Publishes (v1) | Consumes (v1) |
|---|---|
| `contributions.submission_recorded`, `submission_peer_approved`, `submission_approved`, `submission_rejected` | `rewards.voucher_redeemed` → `award_direct(voucher:<id>)` |
| `contributions.karma_awarded`, `karma_reversed`, `karma_penalized`, `karma_adjusted` | `communities.learning_circle_meeting_reported` → `award_direct(lc:<kind>:<id>)` |
| `task.verified` (integration event for `mucoin-service`, [ADR-054](../adr/ADR-054-mucoin-external-consumer.md)) | `interns.intern_work_approved` → `award_direct(intern:<ref>)` |
| | `people.social_link_verified` → `award_direct(social:<link_id>)` |

## Allowed dependencies

`identity_access.public` (authorization), `people.public` (attribution: home path, campus), `learning.public` (task snapshot, once it exists), `building_blocks`.

## What moves from legacy code

- `utils/karma.py` `add_karma` and `remove_karma`: routed through the ledger behind the flag (issue 0095); their karma rows move with the rest of `utils/karma.py`
- the karma writes in `api/dashboard/lc/`, `utils/intern_karma.py` (with `utils/karma.py`'s `change_wallet_karma`), `api/dashboard/profile/profile_serializer.py` and `api/register/serializers.py`
- `api/dashboard/discord_moderator/`
- the Discord bot's karma and wallet SQL, which moves to the internal API (issues 0091, 0103 and the cut-over epic)

## Cut-over steps

1. [0080](../github-issues/0080-ledger-alter.md): Add the karma ledger table and the submission columns (Phase 4)
1. [0081](../github-issues/0081-contributions-module-and-models.md): Create the contributions module and its models (Phase 4)
1. [0082](../github-issues/0082-submission-state-machine.md): Add the submission state machine and ledger key rules (Phase 4)
1. [0083](../github-issues/0083-ledger-property-tests.md): Add property tests for the ledger rules (Phase 4)
1. [0084](../github-issues/0084-record-and-peer-approve.md): Add the record_submission and peer_approve commands (Phase 4)
1. [0085](../github-issues/0085-appraise-and-reverse.md): Add the appraise and reverse_award commands (Phase 4)
1. [0086](../github-issues/0086-penalize-and-adjust.md): Add the penalize and adjust commands (Phase 4)
1. [0087](../github-issues/0087-contributions-selectors.md): Add balance, entry and appraisal-queue selectors (Phase 4)
1. [0088](../github-issues/0088-ledger-concurrency-tests.md): Add MySQL concurrency tests for awards (Phase 4)
1. [0091](../github-issues/0091-internal-contributions-api.md): Add the internal contributions API for the Discord bot (Phase 4)
1. [0093](../github-issues/0093-classify-karma-log.md): Add a command that classifies existing karma rows (Phase 4)
1. [0094](../github-issues/0094-opening-balances-and-backfill.md): Add opening balances and the award backfill (Phase 4)
1. [0095](../github-issues/0095-ledger-writes-flag-and-utils-karma.md): Route utils/karma.py through contributions behind a flag (Phase 4)
1. [0096](../github-issues/0096-move-learning-circle-karma-writes.md): Move learning-circle karma writes onto contributions (Phase 4)
1. [0097](../github-issues/0097-move-intern-karma-writes.md): Move intern karma writes onto contributions (Phase 4)
1. [0098](../github-issues/0098-move-profile-karma-write.md): Move the profile karma write onto contributions (Phase 4)
1. [0099](../github-issues/0099-move-signup-and-referral-wallet-writes.md): Move the signup wallet write onto contributions (Phase 4)
1. [0100](../github-issues/0100-reconciliation-ticket-mode.md): Add nightly karma reconciliation in ticket mode (Phase 4)
1. [0104](../github-issues/0104-rollout-ledger-writes.md): Turn on ledger writes in production (Phase 4)
1. [Epic: Phase 4: finish the contributions cut-over](../github-issues/epics/phase-4-contributions-cutover.md)

## Tests this module needs

- Hypothesis property tests of the ledger rules: generations, reversals, penalties (issue 0083).
- MySQL-tier concurrency tests (issue 0088, `tests/mysql/test_concurrency.py`): two appraisers at once, one Discord message recorded twice at once, an approval racing a reversal, a reversal before its award commits, two awards to one member at once, and one system award key for two members at once. Each runs 20 times; a barrier inside the commands proves each race overlaps. An award during its member's backfill (issue 0094) must wait on the wallet lock, which the test sees in `performance_schema.data_lock_waits`.
- Backfill tests (issue 0094, `tests/mysql/test_backfill.py`): every wallet equals its ledger after a run, a second run writes nothing, and the dry run writes nothing.
- Reconciliation tests (issue 0100, `tests/mysql/test_reconciliation.py`): seeded drift is reported with its users, amounts and sources; no drift reports nothing; two beats run the nightly job once.
- Internal API tests (issue 0091, `tests/api/test_internal_api.py`): every route refuses a client without the scope or the capability and a call that names no member; each command's effect, a retry that changes nothing, and a dry run that leaves no row, no event and no wallet change.
- Characterization tests for every legacy writer before it moves (issues 0095–0099): `tests/characterization/test_utils_karma.py` runs `add_karma` and `remove_karma` with the flag off and on, and `tests/mysql/test_legacy_karma.py` the two commands behind them.
- The writers scan (issue 0095, `tests/architecture/test_legacy_writers.py`): a new direct writer of `karma_activity_log` or `wallet` fails, and so does a listed one that no longer writes.
- The reconciliation report is empty for backend sources for 14 days before ledger writes go to 100%.

## Decisions

The owner's decisions of 2026-12-15, which settled the open questions about the cut-over.

- **Every member holds MEMBER.** An active user, neither suspended nor deleted, holds a global, verified `Mulearner` grant, whether or not a link gives it to them (`building_blocks/authz/core.py`). It is how "any member" is written in a policy: `contributions.record_submission` and `contributions.peer_approve` check for it. A suspended or deleted user holds no grant at all.
- **A Discord submission is keyed by message and task,** `discord:<message id>:<task id>` (`keys.discord_ref`). A skip-level submission is a submission per task, recorded and imported one by one.
- **What the bot decides after classification is never decided again.** Two rules. Issue 0104 runs `contributions_classify` only after the bot's appraisal switch, so no submission is left waiting in `status` after the bot decided it. And until then, no command changes a submission whose `status` waits but whose `appraiser_approved` is TRUE, and `appraisal_queue` leaves it out (issue 0085), so `appraise` can't award it twice.
- **An approval with karma 0 has no award entry.** The classifier keeps such a row `approved` at generation 1, and the backfill (issue 0094) writes no award for it: an award must be above zero, and karma 0 changes no balance. A reversal of it finds no entry and changes nothing.
- **A negative opening entry is held for review.** When a user's opening entry would be below zero (their wallet is negative, or the awards found, less the penalties, add up to more than it), the backfill skips the user and lists them. Someone corrects the wallet, and the backfill runs again for them.
