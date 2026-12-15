"""Replaying dead letters (issue 0063): send parked deliveries to their consumer again, after a fix.

    manage.py replay_dead_letters --consumer gamification.apply_karma_change --dry-run

send(letter) sends an open letter's envelope to its consumer's task, on the consumer's queue, as a
replay. The consumer takes it like any delivery, with its inbox and its retries (consumer.py):

- **Handled, or found in the inbox already:** every open letter of that delivery is resolved
  (consumer.resolve), the spare from two deliveries parked at once included.
- **Failing again:** after its retries it is parked again, and its open letter takes the new error
  and attempts. It stays open.

Consumers live in each module's tasks.py, which Celery imports only when a worker starts. A
manage.py process hasn't imported them, so the command calls load_consumers before why_not: without
it, every letter would look like it had no consumer.

A letter isn't sent, and stays open, while its consumer can't take it (why_not):

- no consumer of that name is registered now (renamed or removed);
- its consumer doesn't subscribe to the event's type;
- its consumer doesn't take the event's version.

A letter for TASK_ENQUEUE (a task the broker refused that dispatch couldn't send, enqueue.py) is
sent to the task it names, and resolved as soon as the broker takes it: sending is all its
handling. It is skipped while no task of that name is registered.
"""

import logging

from celery import current_app

from building_blocks.messaging import enqueue, registry
from building_blocks.messaging.consumer import consumer_task, resolve
from building_blocks.messaging.events import parse_type
from building_blocks.messaging.models import DeadLetter

logger = logging.getLogger(__name__)


def load_consumers() -> None:
    """Import what a worker imports at start (the app's task modules and every app's tasks.py), so
    the registry holds every consumer a worker knows. As on a worker, Celery runs Django's system
    checks first."""
    current_app.loader.import_default_modules()


def why_not(letter: DeadLetter) -> str | None:
    """Why the letter can't be sent to its consumer now, or None when it can."""
    try:
        event_type, version = parse_type(letter.envelope["type"])
    except (KeyError, TypeError, ValueError) as error:
        return f"its envelope has no event type to read ({error})"
    if letter.consumer == enqueue.TASK_ENQUEUE:
        try:
            name = enqueue.task_name(letter.envelope)
        except (KeyError, TypeError) as error:
            return f"its envelope names no task ({error!r})"
        return None if name in current_app.tasks else f"there is no task called {name}"
    try:
        consumer_task(letter.consumer)
    except KeyError:
        return f"there is no consumer called {letter.consumer}"
    subscription = registry.subscription_of(letter.consumer, event_type)
    if subscription is None:
        return f"{letter.consumer} doesn't subscribe to {event_type}"
    if version not in subscription.accepts:
        return f"{letter.consumer} takes {event_type} {subscription.versions}, not v{version}"
    return None


def send(letter: DeadLetter) -> None:
    """Send the letter's envelope to its consumer as a replay. Check why_not first."""
    if letter.consumer == enqueue.TASK_ENQUEUE:
        enqueue.send(current_app, letter.envelope)
        resolve(letter.consumer, letter.event_id)
    else:
        consumer_task(letter.consumer).apply_async(args=[letter.envelope], kwargs={"replay": True})
    logger.info(
        "dead letter %s replayed: %s, event %s",
        letter.id,
        letter.consumer,
        letter.event_id,
        extra={"dead_letter_id": letter.id, "consumer": letter.consumer, "event_id": letter.event_id},
    )
