"""The dispatch task: the relay sends every outbox event to it (issue 0061, ADR-005).

Issue 0062 makes it fan each envelope out to the consumers subscribed to its type
(building_blocks/messaging/registry.py). Until then no type has a consumer, and an event with no
consumer is only counted (docs/architecture/05-events-and-background-work.md): here, a debug log
line, until metrics exist (issue 0043).

The relay sends each event on the queue QUEUE_BY_TYPE names for its short type, or on
DEFAULT_QUEUE. The worker registers this module through the Celery app's include list
(mulearnbackend/celery.py), since autodiscovery finds only building_blocks/tasks.py.
"""

import logging

from building_blocks.messaging.events import parse_type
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


@mu_task(DEFAULT_QUEUE, idempotent=True, name=TASK_NAME)
def dispatch(envelope: dict) -> None:
    """Hand one event to the consumers of its type. None exist yet (issue 0062)."""
    event_type, version = parse_type(envelope["type"])
    logger.debug(
        "no consumer for %s v%s: event %s",
        event_type,
        version,
        envelope.get("id"),
        extra={"event_type": event_type, "event_version": version, "event_id": envelope.get("id")},
    )
