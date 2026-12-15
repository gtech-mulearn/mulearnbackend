"""The dispatch task: the relay sends every outbox event to it (issue 0061, ADR-005).

It sends the envelope to each consumer subscribed to the event's type (registry.py), as that
consumer's own task on its own queue (consumer.py), so one consumer's failure never holds up
another's (issue 0062):

- **A subscriber that takes the event's version** gets the envelope.
- **A subscriber that doesn't** gets a dead letter at once, with attempts 0, and an alert; its
  handler is never called. An event is never dropped silently.
- **A type with no subscriber** is only counted: a debug log line, until metrics exist (issue 0043).
- **Repeated safely.** Dispatch is retried when the database or the broker fails; a consumer sent
  an event twice handles it once (its inbox), and a dead letter is written once.

The relay sends each event on the queue QUEUE_BY_TYPE names for its short type, or on
DEFAULT_QUEUE. The worker registers this module through the Celery app's include list
(mulearnbackend/celery.py), since autodiscovery finds only building_blocks/tasks.py.
"""

import logging

from django.db import DatabaseError
from kombu.exceptions import OperationalError as BrokerError

from building_blocks.messaging import registry
from building_blocks.messaging.consumer import consumer_task, park
from building_blocks.messaging.events import parse_type
from building_blocks.messaging.outbox import is_canonical_uuid
from building_blocks.tasks import DEFAULT_QUEUE, QUEUE_TIME_LIMITS, mu_task

logger = logging.getLogger(__name__)

TASK_NAME = "building_blocks.messaging.dispatch"
# Short event type (such as "contributions.karma_awarded") -> queue. Empty until a type needs a
# queue of its own; every value must be one of QUEUE_TIME_LIMITS.
QUEUE_BY_TYPE: dict[str, str] = {}


def queue_for(event_type: str) -> str:
    """The queue the relay sends an event of this short type on."""
    queue = QUEUE_BY_TYPE.get(event_type, DEFAULT_QUEUE)
    if queue not in QUEUE_TIME_LIMITS:
        raise ValueError(f"QUEUE_BY_TYPE sends {event_type} to {queue!r}, which isn't a queue.")
    return queue


@mu_task(DEFAULT_QUEUE, idempotent=True, name=TASK_NAME, autoretry_for=(DatabaseError, BrokerError))
def dispatch(envelope: dict) -> None:
    """Send one event to each consumer of its type that accepts its version; park it for the rest.

    Retried when the database or the broker fails: a consumer sent the event twice handles it once
    (its inbox), and a dead letter is written once (park)."""
    event_type, version = parse_type(envelope["type"])
    if not is_canonical_uuid(envelope.get("id")):
        raise ValueError(f"the envelope's id must be a lowercase, hyphenated UUID, not {envelope.get('id')!r}")
    subscribed = registry.subscriptions(event_type)
    if not subscribed:
        logger.debug(
            "no consumer for %s v%s: event %s",
            event_type,
            version,
            envelope["id"],
            extra={"event_type": event_type, "event_version": version, "event_id": envelope["id"]},
        )
        return
    for subscription in subscribed:
        if version in subscription.accepts:
            consumer_task(subscription.consumer).apply_async(args=[envelope])
        else:
            accepted = ", ".join(f"v{v}" for v in sorted(subscription.accepts))
            park(
                subscription.consumer,
                envelope,
                error=f"{subscription.consumer} takes {event_type} {accepted}, not v{version}.",
                attempts=0,
            )
