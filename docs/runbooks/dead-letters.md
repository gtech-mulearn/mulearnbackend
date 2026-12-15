# Dead letters: why a delivery was parked, and what to do

**What it is:** a delivery of an event that a consumer gave up on, kept in `dead_letter` with the whole envelope and the last error ([ADR-005](../architecture/adr/ADR-005-transactional-outbox.md), issue 0062).
**Code:** `building_blocks/messaging/consumer.py` (retries, parking), `building_blocks/messaging/dispatch.py` (versions), `building_blocks/messaging/replay.py` (replay, issue 0063).
**Replay:** `manage.py replay_dead_letters --consumer <name>`, after the fix is deployed ([Replaying](#replaying)).

## How a delivery gets parked

| `attempts` | Why | `error` holds |
|---|---|---|
| 8 | The handler failed 8 times in a row, over up to about 4 minutes | The last traceback |
| fewer than 8 | The broker refused the retry, so the delivery was parked rather than lost | The handler's traceback, then `The retry couldn't be sent: …` |
| 0 | The consumer doesn't take the event's version, so it was never called | `<consumer> takes <type> v1, not v2.` |
| 0 | Dispatch couldn't send the event to the consumer's queue, so it was never called | `Dispatch couldn't send the event to <consumer>: …`, then the send's traceback |

Each one logs an error line, `dead letter: <consumer> parked event <id> (<type>) after <n> attempts`, with the field `alert: dead_letter` in JSON logs. A delivery parked while its letter is still open (a replay that failed again, or a repeated delivery) updates that letter's `error` and `attempts`, and the line ends `again`. Until metrics exist (issue 0043), that line is the alert: page on it.

If even the dead letter couldn't be written (the database was down too), a critical line `dead letter not written (alert dead_letter_lost): …` carries the whole envelope in its message. It is the only record left of that delivery: keep it.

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
| Many open for one consumer, the same error | A bug or a missing dependency in that consumer | Fix it and deploy. Replay. |
| `attempts` 0 | A producer publishes a version this consumer doesn't take | Make the consumer take it (`@subscribe(Event, accepts={1, 2})`), deploy, replay. |
| Scattered errors, different consumers | The database or the broker was away for minutes | Check they're back. Replay. |
| `The retry couldn't be sent`, or `Dispatch couldn't send the event` | The broker refused messages | Fix the broker. Replay. |
| Consumer `internal.task_enqueue` | A legacy task the broker refused at commit (`safe_enqueue`), which dispatch couldn't send either. `envelope.data` names the task and holds its arguments. | Fix the broker, or deploy the task if `NotRegistered`. Replay: it sends the task and resolves the letter. |

- **Never delete a dead letter** or set `resolved_at` by hand to clear the alert: the consumer would never see that event. Replay resolves it. The daily purge never touches `dead_letter`.
- **Replaying is safe.** A consumer that already handled the event finds it in its inbox and does nothing.

## Replaying

Deploy the fix first: a replay runs the consumer's code as deployed now. Then, from an app node:

```sh
python manage.py replay_dead_letters --consumer gamification.apply_karma_change --dry-run   # what would be sent
python manage.py replay_dead_letters --consumer gamification.apply_karma_change
python manage.py replay_dead_letters --id 42                                              # one letter
python manage.py replay_dead_letters --all                                                # after an outage, every consumer's
```

It sends each open letter to its consumer's queue, oldest first, and prints one line per letter ending in what it did. It reads the letters open when it starts, 500 at a time, so `--all` after a long outage is fine; a letter parked while it runs waits for the next run.

| Line ends | What it means | The letter |
|---|---|---|
| `sent` | On the consumer's queue, taken like any delivery | Resolved by the worker once handled, or found handled already. If it fails again (8 attempts), it stays open with the new error and the alert fires again. |
| `would send` | `--dry-run`: nothing sent | Open |
| `skipped: there is no consumer called …` | The consumer was renamed or removed | Open. Rename it back, or leave it as the record of what that consumer never saw. |
| `skipped: there is no task called …` | An `internal.task_enqueue` letter for a task this code doesn't have | Open. Deploy the task, or run its work by hand from `envelope.data`. |
| `skipped: … doesn't subscribe to …` / `skipped: … takes … v1, not v2` | The consumer can't take the event yet | Open. Change the consumer, deploy, replay. |
| `not sent: …` | The broker refused it; the command fails at the end | Open. Fix the broker, replay. |

The command reports what it sent, not what was handled: check with the first query above a few minutes later. Running it twice is harmless.

The event is replayed under its own id, with its own correlation id. If the delivery was parked more than 30 days ago, its consumer may have handled the event since and had the inbox row purged: the consumer's own key stops a second effect ([05](../architecture/05-events-and-background-work.md#how-an-event-travels)).

## What a consumer never does

- Drop a delivery silently. It is handled, found in the inbox, or parked here, or (database down too) logged in full.
- Apply an event twice. Its work and its inbox row commit together; an external consumer's far end de-duplicates on the event id.
