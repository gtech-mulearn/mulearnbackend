# Dead letters: why a delivery was parked, and what to do

**What it is:** a delivery of an event that a consumer gave up on, kept in `dead_letter` with the whole envelope and the last error ([ADR-005](../architecture/adr/ADR-005-transactional-outbox.md), issue 0062).
**Code:** `building_blocks/messaging/consumer.py` (retries, parking), `building_blocks/messaging/dispatch.py` (versions).
**Replay:** `manage.py replay_dead_letters --consumer <name>` comes with issue 0063. Until then a parked delivery stays parked.

## How a delivery gets parked

| `attempts` | Why | `error` holds |
|---|---|---|
| 8 | The handler failed 8 times in a row, over up to about 4 minutes | The last traceback |
| fewer than 8 | The broker refused the retry, so the delivery was parked rather than lost | The handler's traceback, then `The retry couldn't be sent: …` |
| 0 | The consumer doesn't take the event's version, so it was never called | `<consumer> takes <type> v1, not v2.` |

Each one logs an error line with `alert: dead_letter`, the consumer and the event id. Until metrics exist (issue 0043), that line is the alert: page on it.

If even the dead letter couldn't be written (the database was down too), a critical line with `alert: dead_letter_lost` carries the whole envelope. It is the only record left of that delivery: keep it.

## Finding them

Read-only. Open dead letters, per consumer:

```sql
SELECT consumer, COUNT(*) AS open, MIN(created_at) AS oldest
FROM dead_letter
WHERE resolved_at IS NULL
GROUP BY consumer;
```

One consumer's, newest first:

```sql
SELECT id, event_id, JSON_UNQUOTE(envelope->'$.type') AS type, attempts, created_at, LEFT(error, 300) AS error
FROM dead_letter
WHERE consumer = 'gamification.apply_karma_change' AND resolved_at IS NULL
ORDER BY id DESC
LIMIT 20;
```

## What to do

| What you see | What it means | What to do |
|---|---|---|
| Many open for one consumer, the same error | A bug or a missing dependency in that consumer | Fix it and deploy. Replay once issue 0063 lands. |
| `attempts` 0 | A producer publishes a version this consumer doesn't take | Make the consumer take it (`@subscribe(Event, accepts={1, 2})`), deploy, replay. |
| Scattered errors, different consumers | The database or the broker was away for minutes | Check they're back. Replay. |
| `The retry couldn't be sent` | The broker refused messages | Fix the broker. Replay. |

- **Never delete a dead letter** or set `resolved_at` by hand to clear the alert: the consumer would never see that event. Replay resolves it.
- **Replaying is safe.** A consumer that already handled the event finds it in its inbox and does nothing.

## What a consumer never does

- Drop a delivery silently. It is handled, found in the inbox, or parked here, or (database down too) logged in full.
- Apply an event twice. Its work and its inbox row commit together; an external consumer's far end de-duplicates on the event id.
