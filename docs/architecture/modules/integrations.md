# `integrations`

**Status at `dev` 7fd66060:** the module does not exist yet. Its tables are mapped in the legacy `db/` app, and the code that writes them is listed below.

**Since issue 0101:** `modules/integrations/` exists, without tables. It has the bot heartbeat ([Heartbeat](#heartbeat) below); the tables and the code that writes them haven't moved yet.

## Purpose

The anti-corruption layers for outside systems: Discord (the desired-state reconciler, role and channel sync, the bot heartbeat) and partner integrations.

## Kind

Generic.

## Tables it owns

`integration`, `integration_authorization`.

## Who writes these tables today

Measured at `dev` 7fd66060 with an AST scan of the backend (file and function), plus other services by name.

| Table | Backend write sites at 7fd66060 (file :: function) | Other writers |
|---|---|---|
| `integration_authorization` | `api/integrations/kkem/kkem_serializer.py` :: `create_kkem_link`<br>`api/integrations/kkem/kkem_views.py` :: `patch`<br>`api/register/serializers.py` :: `create` | — |

## Public API (public.py)

`last_heartbeat(client)`, with the `Heartbeat` contract (issue 0101). Recording a heartbeat is the endpoint's job alone, so `record_heartbeat` isn't offered here. Planned: `reconcile_discord(window)` (an operator command).

## Events

| Publishes (v1) | Consumes (v1) |
|---|---|
| `integrations.discord_sync_requested` | `identity_access.grant_changed`, `gamification.level_changed`, `communities.ig_membership_changed`, `people.user_registered` |

## Allowed dependencies

`contributions.public`, `communities.public`, `people.public`, `identity_access.public`.

## What moves from legacy code

`api/integrations/` and `api/dashboard/discord_moderator/`.

## Cut-over steps

1. [0101](../github-issues/0101-bot-heartbeat-endpoint.md): Add the Discord bot heartbeat endpoint and metric (Phase 4)
1. [0102](../github-issues/0102-bot-sends-heartbeat.md): Send heartbeats from the Discord bot (Phase 4)
1. [0103](../github-issues/0103-bot-shadow-mode.md): Run the bot's karma path through the internal API in shadow mode (Phase 4)
1. [Epic: Phase 4: finish the contributions cut-over](../github-issues/epics/phase-4-contributions-cutover.md)

## Heartbeat

If the Discord bot stops recording karma, nothing else notices: it can go on for days. So the bot reports, about once a minute, how much work it **finished**, not only that it is alive ([ADR-018](../adr/ADR-018-channel-agnostic-contributions.md), issue 0101; the bot side is issue 0102).

`POST /api/v1/internal/integrations/heartbeat/`, an internal route:

- **Who may call:** a service client holding the scope `integrations.heartbeat`. It speaks for itself and sends no `X-Act-As-Discord-Id`: a client without the act-as capability that sends one gets a 403. A client's scopes are set when it is made (`manage.py service_client create discord-bot --scope contributions.write --scope integrations.heartbeat ...`, [runbook](../../runbooks/service-clients.md)); one made without this scope can't gain it.
- **Body:** `{"processed": 12, "channelActivity": 40, "windowSeconds": 60}`. `processed` counts the events the bot finished in the window (karma recorded or refused, not messages seen); `channelActivity` the messages it saw in its channels in the same window. Each count is 0 to 1,000,000 and the window 1 to 3600 seconds; anything else is 400. An unknown key is ignored and logged.
- **Answer:** 200 with `{"client", "processed", "channelActivity", "windowSeconds", "receivedAt"}`. 401 for a caller that isn't a service client, 403 for one without the scope.
- **Dry run:** with `X-Dry-Run: true` the body is checked and answered, but nothing is measured or kept, so a bot in shadow mode doesn't feed the alerts. Rule 2 below then pages for as long as no heartbeat is measured: a bot in shadow mode should send its heartbeats without the header, or rule 2 should be silenced for the shadow period.
- **Retries and windows:** a retried heartbeat counts twice, and the counters add what each heartbeat reports whatever its window. The bot should send one every minute, so the 10-minute rules below see several.

Each heartbeat is measured, labelled `client`, and exported when OpenTelemetry is on (`OTEL_ENABLED`, [doc 11](../11-reliability-and-observability.md#opentelemetry-and-sentry-issue-0043)):

| Metric | Kind | Adds or reports | Shows |
|---|---|---|---|
| `bot_heartbeats` | counter | 1 | how often the bot sends |
| `bot_events_processed` | counter | `processed` | the bot is recording |
| `bot_channel_activity` | counter | `channelActivity` | there was something to record |
| `bot_last_heartbeat` | gauge | when this process last received one, as Unix time | the bot is sending |

Each web process keeps its own, and each process exports its own series. Counts add up across processes, and the latest heartbeat is the largest `bot_last_heartbeat` any process reports. A Prometheus-style store shows the counters with a `_total` suffix and the gauge as `bot_last_heartbeat_seconds`. Processes come and go: every deploy replaces them, and gunicorn replaces a worker after about 2,000 requests. A new process's first exported count is taken as its series' start and lost to `increase()`, so the counters undercount a little all the time. Both counts of one heartbeat go to the same process and are lost together, so rule 1 still compares like with like. A gauge's series ends with its process, so rule 2 reads each series' largest value over the last 30 minutes, not only the live ones.

The latest heartbeat per client is also kept on the state cache for a week (`last_heartbeat(client)` reads it), as a best effort: when the state cache can't be reached the heartbeat is still measured and answered, and a warning is logged. Two heartbeats of one client can be saved at once by two web processes; the one received later is kept, whichever is saved last. The save compares under a short claim on the client. If another save holds the claim through five tries (0.08 s of waiting), as on a slow state cache, this heartbeat isn't kept and a warning is logged, so the earlier one may stay. A kept time more than a minute after a heartbeat's is taken for a host whose clock runs fast, and replaced.

**Alert rules** for the dashboards (a maintainer configures them; the alert itself is out of scope here):

1. **The bot stopped recording:** nothing processed for 10 minutes while the channels were active.
   `sum(increase(bot_events_processed_total{client="discord-bot"}[10m])) == 0 and sum(increase(bot_channel_activity_total{client="discord-bot"}[10m])) > 0`
2. **The bot went silent:** no heartbeat for 10 minutes. Rule 1 can't see this, since both counts stop.
   `(time() - max by (client) (max_over_time(bot_last_heartbeat_seconds{client="discord-bot"}[30m])) > 600) or absent_over_time(bot_last_heartbeat_seconds{client="discord-bot"}[30m])`. The second part takes over once no process has reported a heartbeat for 30 minutes, when the first has no series left; both carry the label `client="discord-bot"`, so the alert stays one alert.

Both page the person named for the ledger ([SLOs and alerts](../11-reliability-and-observability.md#slos-and-alerts)). A quiet server at night has no activity, so rule 1 stays quiet then; rule 2 doesn't.

## Tests this module needs

- The reconciler converges a synthetic 2-hour gap within 15 minutes, driving the same commands the bot uses.
- The heartbeat alert fires within 10 minutes when processing stops.

## Open questions

- The Discord rate-limit budget the reconciler may use.
