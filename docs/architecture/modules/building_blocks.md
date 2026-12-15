# `building_blocks`

**Status at `dev` 7fd66060:** not started. There is no `building_blocks/` package yet; the closest things today are `utils/response.py` (`CustomResponse`), `utils/permission.py` and the paginator in `utils/utils.py`.

## Purpose

Technical plumbing shared by every module: errors, ids, the API envelope and base views, authentication and authorization primitives, configuration, the outbound HTTP client, caching, messaging (outbox, relay, consumers, webhooks), health, flags, the business clock and test helpers. It holds **no business rules** ([ADR-017](../adr/ADR-017-one-layered-module-structure.md)).

## Kind

Plumbing. Not a business module: it has no `public.py`; modules import its packages directly.

## Tables it owns

| Table | Package | Notes |
|---|---|---|
| `outbox_event`, `inbox_record`, `dead_letter` | `messaging` | new, issue 0058 |
| `idempotency_record` | `api` | new, issue 0058 |
| `schedule_run` | `tasks` | new, issue 0066 |
| `feature_flag`, `feature_flag_change` | `flags` | new, issue 0073 (db-scripts #117) |
| `service_client` | `auth` | new, issue 0089 (db-scripts #118) |
| `audit_event` | `audit` | new; replaces `system_action_log` |

## Who writes these tables today

Measured at `dev` 7fd66060 with an AST scan of the backend (file and function), plus other services by name.

| Table | Backend write sites at 7fd66060 (file :: function) | Other writers |
|---|---|---|
| `system_action_log` | `api/dashboard/company/company_views.py` :: `_notify_admins_company_action`<br>`api/dashboard/company/company_views.py` :: `post`<br>`api/dashboard/company/serializers.py` :: `save`<br>`api/dashboard/events/manage_views.py` :: `post`<br>`api/dashboard/intern/leave/leave_views.py` :: `post`<br>`api/dashboard/intern/tasks/tasks_views.py` :: `patch`<br>`api/dashboard/intern/timesheet/timesheet_views.py` :: `patch`<br>`api/dashboard/manage_interns/interns_views.py` :: `patch`<br>`api/dashboard/manage_interns/leave/leave_views.py` :: `patch`<br>`api/dashboard/manage_interns/tasks/tasks_views.py` :: `patch`<br>`api/dashboard/manage_interns/tasks/tasks_views.py` :: `post`<br>`api/dashboard/mentor/admin_views.py` :: `post`<br>`api/dashboard/mentor/mentor_views.py` :: `post`<br>`api/dashboard/mentor/opportunity_views.py` :: `post`<br>`api/dashboard/mentor/serializers.py` :: `create`<br>`api/dashboard/mentor/serializers.py` :: `update` | — |

## Public API (public.py)

Each package exposes a small API, for example:

| Package | Main names |
|---|---|
| `errors` | `DomainError`, `error_code`, `NotFound`, `Conflict`, `Forbidden` |
| `ids` | `uuid7_str()` |
| `clock` | `now()`, `BUSINESS_TZ`, `period_bounds(kind, at)` |
| `api` | `MuLearnAPIView`, `PublicAPIView`, `InternalAPIView`, `RequestSerializer`, `schema` (the OpenAPI service-client scheme and headers), `idempotent`, `parse_query`, `parse_body`, `public_cache` |
| `authz` | `Principal`, `Grant`, `policy`, `require`, `principal_of` |
| `persistence` | `command`, `dry_run` |
| `messaging` | `outbox.publish`, `IntegrationEvent`, `consumer`, `subscribe` |
| `http` | `get_client(name)` |
| `tasks` | `mu_task(queue, *, idempotent)`, `MuTask`, `EtaTooFar` |
| `cache` | `get_or_compute` |
| `config` | `get(name)`, `config_check` |
| `flags` | `declare`, `is_on` |
| `health` | `live`, `ready`, `drain` |
| `request_deadline` | `RequestDeadlineMiddleware`, `read_timeout()`, `pass_through_timeout()`, `raise_if_out_of_time()`, `changed_something()`, `filling(name)`, `remaining()`, `time_to_stop()`, `deadline_for(path)`, `RequestStopped`, `DeadlineExceeded`, `ADMIN_PATHS` |

## Events

None of its own. It carries every module's events.

## Allowed dependencies

Django, DRF, Celery and the standard library. It **never imports `modules` or the legacy packages** (`api`, `db`, `utils`, `mu_celery`). Only `building_blocks.http` imports an HTTP client.

## What moves from legacy code

- `utils/response.py` `CustomResponse` → `building_blocks.api` (the envelope keeps its shape)
- `utils/exception.py` → `building_blocks.errors`
- the paginator in `utils/utils.py` → `building_blocks.api` (keyset pagination next to the legacy paging)
- `system_action_log` writes → `building_blocks.audit` `audit_event`

## Feature flags

`building_blocks/flags.py` is the only flag mechanism ([ADR-031](../adr/ADR-031-feature-flags.md), issue 0074).

- **Declare** a flag in the module's own `flags.py`, with `declare(key, kind=..., owner=..., expires=date(...), default=...)`. A shadow flag also takes `flip_by`. Each app's `flags.py` is imported at startup, and `is_on()` raises for a key nobody declared.
- **A flag that guards a write declares the default that doesn't write (fail closed).** `is_on()` returns the default when the store can't be read, and for a flag that has never been set.
- **Read** it with `is_on(key, user_id=...)`. It reads a snapshot of every row, cached for 30 s on the `state` alias. At N percent a flag is on for the users whose bucket (a SHA-256 of `key:user_id`, 0 to 99) is below N. Raising the percentage keeps the users it already had. A partial rollout reads off without a user id.
- **Set** it with `manage.py flag set <key> on|off|<percent> --reason "..." --by <who>`. The `feature_flag` row and its `feature_flag_change` audit row (state before and after, who, why) are written in one transaction; the row is locked first, so two changes at once can't record the same state before. The snapshot is cleared on commit. `manage.py flag list` shows every declared flag and its state.
- **CI** (`tests/architecture/test_flags.py`) fails once a release flag's expiry, or a shadow flag's `flip_by` date, has passed.
- **Not built yet:** two people for a kill switch during a freeze (ADR-031), and schedule flags' environment defaults (the 2026-11-21 refinement). Each arrives with its first flag.

## Service clients

Machine callers of the internal API, such as the Discord bot ([ADR-046](../adr/ADR-046-tokens-keys-service-clients.md), issue 0090). The code is `building_blocks/auth/service_clients.py` and `building_blocks/api/service_authentication.py`; rotating a secret is in [the runbook](../../runbooks/service-clients.md).

- **An internal endpoint** subclasses `InternalAPIView`, sets `required_scope = "<module>.<action>"`, and is routed in `modules/internal_urls.py`, mounted at `/api/v1/internal/`. A fitness test (`tests/architecture/test_internal_views.py`) keeps internal views and internal routes together.
- **A client signs in** with `Authorization: Service <name>:<secret>`. The secret is 32 random bytes, shown once, stored only as a `pbkdf2_sha256` hash. A wrong secret, an unknown or disabled client, or no service credentials at all (a member's token included) get 401.
- **In order, each call** needs the view's scope (403 `identity_access.scope_missing`), then fits in the client's quota this minute (429, with `Retry-After`).
- **Acting for a member.** A client with the `discord_member` capability may send `X-Act-As-Discord-Id`. `request.principal` is then that active member, with their grants, stamped with the client's id. Without the capability the header gets 403 `identity_access.act_as_refused`; a value that isn't a Discord id gets 400; no active member with it gets 404 `identity_access.member_not_linked`. Without the header the principal is the client alone, with no grants.
- **Failed sign-ins** are limited to 10 a minute per caller address, before any hashing. A secret the process has already verified skips the limit, so wrong secrets sent for a client's name can't lock out the client itself.
- **Hashing once per process.** A pbkdf2 check costs about 0.1 s, so a verified secret is remembered as an HMAC under a key that exists only in the process. The row is read on every call: disabling a client, or the end of a rotation's grace period, takes effect at once.
- **The counters** (quota and failed sign-ins) are one-minute windows on the `state` alias. When it is down they count in each process instead: coarser, never open. A count adds what the process couldn't write to what the alias holds, so an alias that answers reads but refuses writes still sees every failure.
- **A view made for a member** lists `ActsForMember` after `RequireService`: a call that names no member gets 400 `identity_access.act_as_required`. The contributions routes are all made for a member.
- **Dry runs** (issue 0091). A call to an internal view with `X-Dry-Run: true` runs inside `persistence.dry_run()`, a transaction that is always rolled back, and answers as the real call would, with `X-Dry-Run: true` in the response (`building_blocks/api/dry_run.py`, branching in `MuLearnAPIView.dispatch`). Any value but `false` is a dry run, so a mistyped header never writes; a value that is neither `true` nor `false` is then refused, 400 `platform.invalid_dry_run`. The command guard accepts the dry run's transaction as it accepts a test case's. What isn't in the database isn't rolled back: the call counts against the quota, and its log lines are written. Token views ignore the header.
- **The OpenAPI schema** shows an internal view under the service-client scheme alone (`serviceAuth`, `Authorization: Service <name>:<secret>`), since the project's default token scheme gets 401 there. Its `@extend_schema` lists the headers `ACT_AS_PARAMETER` and `DRY_RUN_PARAMETER` (`building_blocks/api/schema.py`).
- **Request bodies** of module views are `RequestSerializer`s (`building_blocks/api/serializers.py`): an unknown key is ignored and logged, where a legacy serializer refuses it ([07-api-standards.md](../07-api-standards.md#the-compatibility-promise)).
- **Changes** go through `manage.py service_client create|rotate|disable` (and `list`), each logged with `--by` and `--reason`.
- **Not built yet:** the `audit_event` row ADR-032 asks for on each client change and each act_as use. Until `building_blocks.audit` exists, the log line is the record. The caller's address comes from DRF's `get_ident`, which trusts `X-Forwarded-For` until the `NUM_PROXIES` setting (issue 0033) is set to the measured proxy hop count ([08-auth-and-permissions.md](../08-auth-and-permissions.md#abuse-controls-on-authentication)); until then a caller that varies the header escapes the failed sign-in limit.

## Outbox relay

Committed outbox rows reach the broker at least once ([ADR-005](../adr/ADR-005-transactional-outbox.md), issue 0061). The code is `building_blocks/messaging/relay.py`, run by `manage.py outbox_relay` ([the runbook](../../runbooks/outbox-relay.md)).

- **Claim, send, mark.**
  - A pass locks up to 200 due rows with `FOR UPDATE SKIP LOCKED`, oldest first. A row is due while `published_at` is null and `claimed_until` is null or past.
  - It sets their `claimed_until` 60 s ahead, adds 1 to `attempts`, and commits.
  - It sends each envelope outside any transaction, then marks only the rows it sent.
  - `relay_once()` refuses to run inside `transaction.atomic()`, where the claim wouldn't commit before the send.
- **Several relays** may run, one per node. A relay skips the rows another is claiming, and a committed claim keeps them from every other relay until it expires.
- **The send** is the task `building_blocks.messaging.dispatch`, with the envelope, on the queue `dispatch.QUEUE_BY_TYPE` maps the event's short type to (default `default`). Dispatch hands it to the event's consumers (*Consumers* below).
- **A failed send** leaves its row claimed and unmarked, so a relay sends it again once the claim expires. A row that keeps failing doesn't hold up the rows after it.
- **Every wait on the broker is bounded.** The relay sends over a connection of its own per thread (`relay.broker_connection`), with 2 s connect and socket timeouts and one retry, so a send to a hung broker fails within about 8.5 s (`LONGEST_SEND_SECONDS`). A failed send drops the connection; the next send makes a new one.
- **A pass stops sending early** after 3 failures in a row (the broker is down), when less than 10 s of its claim is left, or on SIGTERM. The time left is counted from the `claimed_until` the database wrote, so a slow claim leaves less of it. The rows it didn't send wait for their claim to expire.
- **At least once.** A crash between a send and its mark sends that row again; consumers deduplicate by event id (issue 0062).
- **The command**:
  - waits 1 s after a pass that sends nothing;
  - after a failed pass, backs off from about 1 s, doubling to 30 s, with jitter;
  - stops cleanly on SIGTERM;
  - logs the outbox lag once a minute: the age of the oldest unpublished event, as a warning from 5 minutes. The log line stands in for the metric until OpenTelemetry is wired (issue 0043).
- **Not built yet:** the `relay` role and the worker groups in `deploy/compose.yml`, which wait for that file (issue 0037). `docker-compose.local.yml` runs one relay.

## Consumers

Each event reaches every consumer of its type once in effect, though it may be delivered more than once ([ADR-005](../adr/ADR-005-transactional-outbox.md), issue 0062). The code is `building_blocks/messaging/consumer.py` and `registry.py`; parked deliveries are in [the dead-letter runbook](../../runbooks/dead-letters.md).

```python
# modules/gamification/tasks.py
@subscribe(KarmaAwarded)                       # takes KarmaAwarded.VERSION; accepts={1, 2} for more
@consumer("gamification.apply_karma_change", queue="projections")
def on_karma_awarded(envelope: dict) -> None:
    progress.apply_karma_change(envelope)
```

- **Where consumers live.** In the module's `tasks.py` ([04-module-rules.md](../04-module-rules.md)). Celery's autodiscovery imports the `tasks.py` of every installed app, and every module is one (`tests/architecture/test_task_routing.py`), so every worker knows every subscription.
- **Fan-out.** `dispatch` sends the envelope to each subscriber that takes its version, as the task `consumers.<name>` on the consumer's queue, so one consumer's failure never holds up another's. A subscriber that doesn't take the version gets a dead letter at once (attempts 0) and is never called. A type with no subscriber is only logged, at debug.
  - Each consumer's send is tried on its own, so one that fails doesn't stop the rest. Dispatch retries, sending only to the consumers it couldn't reach, up to 5 times. A retry that reaches a worker without one of them (a deploy in between) counts it as unsent too.
  - With no retry left, or if the broker refuses the retry, it parks the event for each consumer it couldn't reach (attempts 0). The relay has marked the event published, so a replay is then the only way it arrives.
- **The inbox.** A consumer's handler runs as a `@command` of the module that owns it (the name's first part), in one transaction that first inserts `inbox_record (consumer, event id)`:
  - A duplicate key means the event was handled, and the delivery does nothing.
  - A second delivery arriving while the first runs waits on that row, then finds it.
  - Any error rolls back the handler's writes and the inbox row together.
- **External consumers** (`external=True`: webhooks, partner calls) run outside any transaction, since a call can't be rolled back. The inbox row is written only after the handler succeeds, so a failure between the two calls the far end again; it de-duplicates on the event id.
- **Retries.** A failed delivery is tried 8 times in all (`ATTEMPTS`), each after a random delay up to 2 × 2ⁿ s, at most 600 s. Then it is parked in `dead_letter` with the whole envelope and the last error, and an error log line with `alert: dead_letter` stands in for the alert until metrics exist (issue 0043).
  - A delivery whose retry the broker refuses is parked too; acknowledged as failed, it would be lost.
  - A delivery repeated after it was parked, or a replay that fails again, finds the open dead letter and gives it its own error and attempts: the letter shows the latest failure, and the alert line says `again`. Two parking at the same moment can each add one (the check and the insert are two statements); a replay resolves both, so the spare costs one alert.
  - If even the dead letter can't be written, a critical line (`alert: dead_letter_lost`) carries the envelope in its message, so text logs keep it too.
- **Handlers are plain functions.** `@consumer` refuses an async or generator function: called like a function, it would return without running, and the delivery would be recorded as handled.
- **Context.** While the handler runs, the envelope's `correlationid` is the request id, so its log lines and the events it publishes carry it. A handler that publishes passes `causation_id=envelope["id"]`.
- **Handlers are idempotent on their own key too.** A replay comes under the same event id, but the same fact can arrive under two ids ([05](../05-events-and-background-work.md#how-an-event-travels)).
- **Replay** (issue 0063, `building_blocks/messaging/replay.py`). After a fix is deployed, `manage.py replay_dead_letters --consumer <name>` (or `--id <n>`, or `--all` after an outage; `--dry-run` to list) sends each open letter to its consumer again, oldest first, as a replay. The consumer takes it like any delivery, inbox and retries included:
  - Handled, or found in the inbox already: every open letter of that delivery is resolved, after the handler's commit. If resolving fails, the retry finds the event in the inbox and resolves then.
  - Failing again: parked again, and the letter stays open with the new error.
  - A letter its consumer can't take now (no such consumer, no subscription to the type, or a version it doesn't take) is skipped and stays open. A letter the broker refuses stays open, and the command fails after sending the rest.
  - The command first imports what a worker imports (`replay.load_consumers`): consumers live in the modules' `tasks.py`, which a `manage.py` process hasn't imported. It reads the letters open when it starts, 500 at a time, so a backlog needn't fit in memory; a letter parked meanwhile waits for the next run.
- **Retention** (issue 0063, `building_blocks/messaging/retention.py`). Published outbox rows and inbox rows older than 30 days are deleted daily at 21:15 UTC on the `bulk` queue (`messaging-purge-daily`), and by hand with `manage.py purge_messaging [--dry-run]`:
  - An outbox row is deleted only once published; an unpublished row never is, however old. An inbox row is deleted on `processed_at` alone.
  - Each batch is one `DELETE … ORDER BY … LIMIT 5000` in autocommit, walking its index, with 0.5 s between batches; a purge inside a transaction is refused. The SQL names its condition itself: `inbox_record`'s key is `(consumer, event_id)`, but Django sees only `consumer`, so an ORM delete could take a consumer's young rows.
  - The daily run starts no batch after 20 minutes, inside the queue's limit; the next run goes on. Dead letters are never purged.
- **safe_enqueue** (issue 0069, `building_blocks/tasks.py`, `building_blocks/messaging/enqueue.py`). Legacy code sends a task with `safe_enqueue(task, *args, **kwargs)`, never `.delay()`:
  - Inside a transaction it sends on commit, and a rollback sends nothing; outside one it sends at once.
  - The send goes over the relay's bounded connection (`relay.send_bounded`: 2 s timeouts, one retry), so a hung broker fails it in seconds instead of holding the request.
  - If the broker refuses the send, the task goes in the outbox as an `internal.task_enqueue` row (task name and arguments), in a transaction of its own, with a warning log line; the request still succeeds. The relay sends the row to dispatch, which sends the task to its own queue. If the outbox insert fails too, `safe_enqueue` raises, after a critical log line with `alert: task_lost`.
  - Arguments must be plain JSON (str, int, float, bool, None, lists, dicts with string keys), since the outbox keeps them as JSON; anything else raises `TypeError` at the call. They are copied at the call.
  - A task dispatch can't send (the broker again, or a worker without the task) is retried, then parked under the consumer name `internal.task_enqueue`. Replaying it sends the task and resolves the letter at once.
  - At least once: a relay or dispatch that crashes after sending can send the task twice, like any event.
  - The row isn't an integration event: no module reads it, and it holds the task's arguments, as the broker message would, until the purge deletes it 30 days after it is sent. Each call site moved to `safe_enqueue` (issue 0070) is checked for what its arguments hold.
- **send_on_commit** (issue 0070, `building_blocks/tasks.py`). For a task whose arguments must never be written down, such as the Discord access token `onboard_user` takes: `send_on_commit(task, *args, **kwargs)` sends on commit (nothing on rollback, at once outside a transaction) over the same bounded connection, with the same plain-JSON check and copy. It never uses the outbox: a refused send raises the broker's error, as `.delay()` did, and the task is lost.
- **Request code sends no task directly** (issue 0070). `api/` and `utils/` send tasks with `safe_enqueue` or `send_on_commit`; `tests/architecture/test_request_task_sends.py` fails on a `.delay()` or `.apply_async()` call there, tests excluded. The call sites moved:
  - `process_achievement_event` (the achievement event's id), from `AchievementEventProducer.emit`, which the daily streak task calls: now sent after the event commits, so the task finds it.
  - `bulk_check_and_issue_achievements` (two ISO dates), from `POST /api/v1/dashboard/achievement/bulk-claim/` (API key).
  - `fetch_and_attach_poster` (record id, poster URL, folder, field, and on a change the old poster's path), from creating and changing an Office Hours session with a remote poster URL.
  - `send_activity_push` (recipient ids, push text, the feed fields as strings), from every personal notification once its rows are written, when push is on for its type.
  - `send_email` (the new user's id, muID, email, role and name), from `POST /api/v1/register/`. If the broker refuses it, its outbox row keeps these until the purge, 30 days after it is sent.
  - `onboard_user` (a Discord access token and the user's id), from `GET /api/v1/register/connect-discord/`, with `send_on_commit`.

## Request deadline

Issue 0033, [ADR-006](../adr/ADR-006-gunicorn-gthread-behind-nginx.md): `building_blocks/request_deadline.py`.

- **9 s, or 29 s on the long admin paths.** nginx gives up one second later (10 s, 30 s), so a read that nobody will receive the answer to stops holding a thread and the database.
  - `ADMIN_PATHS` lists the admin routes that may run long: imports, exports, CSV downloads, reports and bulk writes. `deploy/nginx/mulearn.conf` lists the same ones.
  - `tests/test_serving_config.py` fails when the two lists or the timeouts drift apart, when a path matches no route, or when a route named `csv`, `export`, `import` or `bulk-*` gets 9 s (the one exception, the public `college-wise-lc-report/csv/`, is listed there with its reason).
- **The deadline counts from when nginx passed the request on**, once it had read the body: the moment nginx's own read limit starts. nginx sends that time in `X-Request-Start`, so the wait for a free gunicorn thread counts too, however long it was: gunicorn still runs a request it takes from its queue after nginx has given up, and such a request is refused. nginx and the app must share a clock (the same host, or NTP).
- **A request whose time ran out before it started is refused, whatever its method.** Nothing has happened yet, and nginx has stopped waiting, so running it would only overlap the client's retry.
- **Only a GET or HEAD request that hasn't changed anything is stopped.**
  - Its `SELECT`s carry the time left as a MySQL `MAX_EXECUTION_TIME` hint, and one due after the deadline isn't sent. Neither is its first change, nor a call marked with `changed_something()`: nothing has happened yet.
  - The request then answers 503 `platform.deadline_exceeded`.
- **A request that changes something runs to the end.**
  - After a change, stopping would leave half the work behind. A change is any SQL statement other than `SELECT`, `SHOW`, `SET`, `EXPLAIN`, `DESCRIBE` or a savepoint (a `(SELECT …) UNION (SELECT …)` is a read too), any `building_blocks.http` call other than GET, HEAD or OPTIONS, `external_json_request`'s POST, and any other outbound call marked with `changed_something()`, such as the Discord code exchange in a GET, and a task sent with `safe_enqueue` or `send_on_commit`. A send inside a transaction counts when it is arranged, not at commit: a GET whose time is up is stopped there, inside the block, which rolls back.
  - POST, PUT, PATCH and DELETE requests are never stopped once started. Many call another service before their first write here, with `requests` directly where no hook sees the call.
  - So such a request can outlive nginx: nginx answers 504 at its limit while it runs on, and a client that retries may overlap it. The middleware logs each request that runs past its deadline; each is a write to make faster or move into a Celery task.
- **The request filling a shared cache gets up to a minute for the build.** Stopped at 9 s every time, a slow build would never be stored and every later request would be stopped too.
  - On a miss, the shared caches build and store inside `with request_deadline.filling(name):`. They are the leaderboard, the landing stats, the district and zone rankings, the active user count, the campus analytics, the karma feed, the mentor scope metrics, the IG lists and `cache_view_response`. Caches kept per user don't use it.
  - One request at a time, across every server, claims `name` (`deadline-fill:<name>`, lapsing after 90 s). Until the block ends it is stopped 60 s after its claim (`FILL_SECONDS`) instead of at its deadline, and its `SELECT`s carry that limit. Every other request that misses meanwhile builds as before and is stopped at its deadline, so a burst of misses can't hold every thread.
  - The claim is in the default cache, where the build is stored, not in the state Redis. While that cache is down, `cache.add()` returns nothing and no request claims: a build that can't be stored mustn't outlive the deadline. An evicted claim only lets a second request fill at the same time.
  - Each claim holds a token of its own (`building_blocks.cache.claim()`), and a request lets go at the end of the block only of a claim that still holds its token (`let_go()`). A claim that lapsed or was evicted may be another request's by then. Python work between statements isn't held to the 60 s, so a fill can outlast its claim: a second request can then fill too, which costs a second build and nothing else. `let_go()` reads and deletes in two steps, so a claim that lapses and is claimed again in between is deleted too: the cost is the same second build.
  - The leaderboard's rebuild lock, on the state Redis, is claimed the same way and lasts as long as the fill's claim. A build that runs longer (with `REQUEST_DEADLINES` off nothing stops it) lets the lock lapse, and the next miss builds beside it: a second build, nothing worse. A lock nobody lets go of (its worker killed, or an `add` that timed out after it was stored) holds for up to 90 s, during which each miss waits 3 s and builds on its own.
  - A fill doesn't cap the total: misses on many different keys at once (per campus, per mentor scope) can each claim a minute.
  - After the block the request is held to its deadline again; a fill isn't a change.
- **Statements Django sends while it sets up a new connection are never stopped,** so a connection is never left half set up, which a persistent connection (issue 0046) would keep.
- **The stop is `RequestStopped`, a `BaseException`,** so legacy `except Exception` blocks can't catch it and carry on as if a row were missing. The middleware is last in `MIDDLEWARE` and turns the stop into the 503; every other middleware handles that answer, CORS among them.
- **Outbound HTTP:**
  - `read_timeout(timeout)` shortens a read-only call to the time left in a request that can be stopped. `building_blocks.http` applies it to GET, HEAD and OPTIONS, and `external_json_request` to its GETs.
  - `pass_through_timeout(timeout)` shortens a call whose answer goes straight back to the client, such as the auth proxies, in any request that hasn't changed anything, whatever its method: nginx would answer 504 at the same moment, and either way the client can't tell whether the other service acted.
  - Any other call that may change something in another service, such as `external_json_request`'s POST, is never shortened, because that service may already have acted on it.
  - `raise_if_out_of_time()` goes where a shortened call failed: when the request's time is up, the client gets the 503 it can retry, not the view's own error, which looks final. `building_blocks.http` does this itself; for any transport error once the time is up it counts no breaker failure, since requests raises `ConnectionError`, not `Timeout`, for a body read that timed out.
- **Off until `REQUEST_DEADLINES` is on.** It goes on with the gunicorn and nginx cut-over (issues 0045 and 0047). While it is off, SQL and timeouts stay as they were.
  - Before it goes on, look at the overrun log lines from staging: each request that ran past its deadline is one to make faster or move into a Celery task. The line ends "after changing something" for a write and "after filling a shared cache" for a fill.
  - Streaming responses aren't covered: they send their body after the middleware returns.
  - Celery tasks have no request deadline; their limits are in `building_blocks/tasks.py`.

## Cut-over steps

The foundation issues, in order:

1. [0009](../github-issues/0009-make-api-directories-packages.md): Make every directory under api/ a package (Phase 1)
1. [0010](../github-issues/0010-ruff-for-new-code.md): Add ruff with checks on new code (Phase 1)
1. [0014](../github-issues/0014-building-blocks-skeleton.md): Create the building_blocks package and its import contracts (Phase 1)
1. [0015](../github-issues/0015-uuid7-ids.md): Add UUIDv7 id helpers (Phase 1)
1. [0016](../github-issues/0016-business-clock.md): Add the business clock with IST period bounds (Phase 1)
1. [0017](../github-issues/0017-domain-error-registry.md): Add the DomainError registry with stable codes (Phase 1)
1. [0018](../github-issues/0018-request-context-and-json-logs.md): Add request ids and JSON logging (Phase 1)
1. [0019](../github-issues/0019-envelope-code-and-exception-handler.md): Add code and requestId to the envelope, with one exception handler (Phase 1)
1. [0020](../github-issues/0020-typed-configuration.md): Add typed configuration and config_check (Phase 1)
1. [0021](../github-issues/0021-command-decorator.md): Add the `@command` decorator and its transaction guard (Phase 1)
1. [0022](../github-issues/0022-outbound-http-client.md): Add the outbound HTTP client with timeouts and a circuit breaker (Phase 1)
1. [0023](../github-issues/0023-modules-package-and-generator.md): Add the modules package and the new_module generator (Phase 1)
1. [0026](../github-issues/0026-base-api-views.md): Add MuLearnAPIView and PublicAPIView (Phase 1)
1. [0027](../github-issues/0027-authz-core.md): Add principals, grants and the policy registry (Phase 1)
1. [0032](../github-issues/0032-health-endpoints.md): Add live and ready health endpoints with a drain flag (Phase 2)
1. [0043](../github-issues/0043-opentelemetry-and-sentry.md): Wire up OpenTelemetry and Sentry (Phase 2)
1. [0044](../github-issues/0044-slow-query-logging.md): Log slow queries with their request id (Phase 2)
1. [0058](../github-issues/0058-messaging-tables-alter.md): Create the outbox, inbox, dead-letter and idempotency tables (Phase 3)
1. [0059](../github-issues/0059-outbox-publish.md): Add the outbox models and outbox.publish_raw (Phase 3)
1. [0060](../github-issues/0060-cloudevents-envelope.md): Add IntegrationEvent with CloudEvents names and a payload test (Phase 3)
1. [0061](../github-issues/0061-outbox-relay.md): Add the outbox relay (Phase 3)
1. [0062](../github-issues/0062-consumers-inbox-and-dead-letters.md): Add consumers with inbox de-duplication, retries and dead letters (Phase 3)
1. [0063](../github-issues/0063-replay-and-purge-commands.md): Add dead-letter replay and outbox purge commands (Phase 3)
1. [0065](../github-issues/0065-task-base-class.md): Add a task base with time limits, acks_late and backoff (Phase 3)
1. [0066](../github-issues/0066-schedule-run-alter.md): Create the schedule_run table (Phase 3)
1. [0067](../github-issues/0067-schedule-slot-claims.md): Claim each scheduled slot once and record heartbeats (Phase 3)
1. [0069](../github-issues/0069-safe-enqueue.md): Add safe_enqueue for legacy .delay() calls (Phase 3)
1. [0073](../github-issues/0073-feature-flag-tables-alter.md): Create the feature flag tables (Phase 3)
1. [0074](../github-issues/0074-feature-flag-store.md): Add the persisted feature flag store (Phase 3)
1. [0089](../github-issues/0089-service-client-alter.md): Create the service_client table (Phase 4)
1. [0090](../github-issues/0090-service-clients.md): Add service clients and InternalAPIView (Phase 4)

## Tests this module needs

- Unit tests for every package, with no database where possible.
- The relay and consumers on the MySQL tier: two relays at once, redelivery, unknown versions, dead letters, replay, retention.
- The `@command` guard raises when one module's command runs inside another's transaction.
- Dry runs: on-commit callbacks dropped, the guard, no deadlock retry, refused inside a command (`building_blocks/tests/test_dry_run.py`); rows and outbox events never committed, locks held until the rollback (`building_blocks/tests/mysql/test_dry_run.py`); `X-Dry-Run` through a real internal route (`building_blocks/tests/mysql/test_service_clients.py`).
- `RequestSerializer` ignores and logs unknown keys (`building_blocks/tests/test_request_serializer.py`).
- The payload test rejects personal-looking event keys.
- Flags: bucketing, the snapshot and the defaults with the store down (SQLite tier, store faked); audit rows, the transaction and two changes at once (`building_blocks/tests/mysql/test_flags_store.py`).
- Consumers: the registry, `@consumer`'s rules and dispatch's fan-out (`building_blocks/tests/test_consumers.py`); redelivery, a delivery during the first, the work and the inbox row rolling back together, the module's command, retries, dead letters, a refused retry, unaccepted versions, external consumers and the correlation id (`building_blocks/tests/mysql/test_consumers.py`); every module an installed app, so a worker imports its `tasks.py` (`tests/architecture/test_task_routing.py`).
- Replay and retention: which letters can be replayed, the commands' arguments, the daily purge's wiring (`building_blocks/tests/test_replay_and_purge.py`); a replayed letter run once and resolved, one handled meanwhile, two letters of one delivery, a replay failing again, a resolve that fails, external consumers, skipped letters, a dry run, `--id`, refused sends, batches and a letter parked meanwhile, the worker's modules imported first (`building_blocks/tests/mysql/test_dead_letter_replay.py`); that import in a fresh process (`building_blocks/tests/test_replay_and_purge.py`); what the purge keeps (unpublished, at and within the cutoff, young rows of a consumer with old ones), batches and pauses, the time budget, a dry run, transactions refused, each batch's index, the command and the daily task (`building_blocks/tests/mysql/test_messaging_purge.py`).
- safe_enqueue: plain-JSON arguments, a send outside a transaction over the bounded connection, a broker that never answers, dispatch sending an enqueued task, retrying and parking it, and replay's checks (`building_blocks/tests/test_safe_enqueue.py`); a send after commit only, a rollback, arguments copied at the call, a refused send stored in the outbox and sent by the relay, both stores failing, and a parked task replayed and resolved (`building_blocks/tests/mysql/test_safe_enqueue.py`). send_on_commit: a send at once over the bounded connection, a refusal raised and nothing stored, and plain-JSON arguments (`building_blocks/tests/test_safe_enqueue.py`); a send after commit only, none on rollback, and a refusal at commit raised with the outbox left empty; in a GET, a send inside a transaction counted as a change when it is arranged, and one past the deadline stopped inside the block, which rolls back (`building_blocks/tests/mysql/test_safe_enqueue.py`). Each moved call site has a test that its task is sent, after commit, with the arguments it always took (issue 0070).
- Outbox relay: the loop, backoff, lag and SIGTERM, the dispatch task, and a send to a broker that never answers (`building_blocks/tests/test_outbox_relay.py`); claim, send and mark, failures, stopping mid-pass or on a slow claim, a relay skipping another's claim, two relays at once and no lock held while sending (`building_blocks/tests/mysql/test_outbox_relay.py`).
- Service clients: the internal views' access rule, refusals, counters and their fallback (`building_blocks/tests/test_service_clients.py`); hashed secrets, rotation, acting for a member, the limits through a real route and the command (`building_blocks/tests/mysql/test_service_clients.py`).

## Open questions

- Which secret store each environment uses (SSM Parameter Store or Secrets Manager) is the platform admin's call.
