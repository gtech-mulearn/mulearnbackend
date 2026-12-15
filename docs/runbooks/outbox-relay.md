# Outbox relay: run it, read its lag, find stuck events

**What it does:** sends committed outbox events (`outbox_event`) to the broker, at least once ([ADR-005](../architecture/adr/ADR-005-transactional-outbox.md), issue 0061).
**Code:** `building_blocks/messaging/relay.py`, `building_blocks/management/commands/outbox_relay.py`.
**How it runs:** `manage.py outbox_relay`, as its own long-running process, one per node. Locally, `docker compose -f docker-compose.local.yml up -d` starts one (the `relay` service).

## Running it

```sh
manage.py outbox_relay [--batch 200] [--idle-seconds 1]
```

- Several relays may run at once; each claims different rows (`SKIP LOCKED`).
- SIGTERM (or Ctrl-C) stops it cleanly. The pass in progress marks what it sent; the rest wait for their claim to expire (60 s) and any relay sends them. Stopping loses nothing.
- A send to a broker that doesn't answer fails within about 8.5 s (2 s timeouts, one retry), well inside the 60 s claim, and is logged as `wasn't sent`.
- A failed pass (the database away, say) is logged as `outbox relay pass failed (N in a row)`, and the relay tries again after 1 s, doubling to 30 s. It never exits on its own, so a relay that keeps logging this needs its database or broker fixed, not a restart.

## Reading the lag

Once a minute the relay logs `outbox lag <N> s`, the age of the oldest event not yet sent. It is a warning from 5 minutes, the paging threshold in [11-reliability-and-observability.md](../architecture/11-reliability-and-observability.md).

| What you see | What it means | What to do |
|---|---|---|
| The lag stays near 0 | Events go out as they are committed | Nothing |
| The lag grows, and `wasn't sent` errors repeat | The broker (the `state` Redis) refuses or is unreachable | Fix the broker. The relay sends the backlog by itself once it can. |
| The lag grows, no errors | No relay is running, or every relay is stuck | Check the relay processes are up. Start one. |
| The lag grows, and one event's `wasn't sent` error repeats with a rising attempt number | That event alone fails to send | Find it (below); the events after it still go out. |

## Finding stuck events

Read-only. Unsent events, oldest first, with how many passes have claimed each:

```sql
SELECT id, event_id, type, occurred_at, claimed_until, attempts
FROM outbox_event
WHERE published_at IS NULL
ORDER BY id
LIMIT 50;
```

- `attempts` counts the passes that claimed the event; a sent event usually shows 1.
- `claimed_until` in the future: a relay holds it now, or held it and failed to send it.
- Never set `published_at` by hand to clear an event: its consumers would never see it. Fix the cause and let the relay send it.

## What the relay never does

- Drop an event. A row that keeps failing is tried again every 60 s until it is sent.
- Send an event that wasn't committed: it reads only committed rows.
- Promise exactly once. A relay that dies between sending and marking sends those events again; consumers deduplicate by event id (issue 0062).
