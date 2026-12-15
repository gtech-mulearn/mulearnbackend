"""The dispatch task: the relay sends every outbox event to it (issue 0061, ADR-005).

It sends the envelope to each consumer subscribed to the event's type (registry.py), as that
consumer's own task on its own queue (consumer.py), so one consumer's failure never holds up
another's (issue 0062):

- **A subscriber that takes the event's version** gets the envelope.
- **A subscriber that doesn't** gets a dead letter at once, with attempts 0, and an alert; its
  handler is never called. An event is never dropped silently.
- **A type with no subscriber** is only counted: a debug log line, until metrics exist (issue 0043).
- **A send that fails is retried, to that consumer only.** Dispatch tries each consumer's send (or
  dead letter) on its own; a failure doesn't stop the rest. Dispatch then retries, naming only the
  consumers it couldn't reach, up to MAX_RETRIES times. When it has no retry left, or the broker
  refuses the retry, it parks the event for each of them (attempts 0), so a replay can still deliver
  it: the relay has marked the event published and won't send it again.
- **Repeated safely.** A consumer sent an event twice handles it once (its inbox), and a repeated
  dead letter finds the open one.
- **A task the broker refused** (internal.task_enqueue, issue 0069) has no consumer: dispatch sends
  the task it names itself (enqueue.py). A send that fails is retried and parked the same way, under
  the consumer name TASK_ENQUEUE.

The relay sends each event on the queue QUEUE_BY_TYPE names for its short type, or on
DEFAULT_QUEUE. The worker registers this module through the Celery app's include list
(mulearnbackend/celery.py), since autodiscovery finds only building_blocks/tasks.py.
"""

import logging

from celery.exceptions import Retry

from building_blocks.messaging import enqueue, registry
from building_blocks.messaging.consumer import backoff, consumer_task, describe, park, park_or_log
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


@mu_task(DEFAULT_QUEUE, idempotent=True, name=TASK_NAME, bind=True)
def dispatch(self, envelope: dict, consumers: list[str] | None = None) -> None:
    """Send one event to each consumer of its type that accepts its version; park it for the rest.

    ``consumers`` is set on a retry: the consumers the last attempt couldn't reach, the only ones
    tried again. A retry can reach a worker whose code doesn't have one of them (a deploy in
    between): that one counts as unsent too, so it is tried again and, at the end, parked."""
    event_type, version = parse_type(envelope["type"])
    if not is_canonical_uuid(envelope.get("id")):
        raise ValueError(f"the envelope's id must be a lowercase, hyphenated UUID, not {envelope.get('id')!r}")
    if event_type == enqueue.TASK_ENQUEUE:
        try:
            enqueue.send(self.app, envelope)
        except Exception as error:
            _retry_or_park(self, envelope, {enqueue.TASK_ENQUEUE: error})
        return
    subscribed = registry.subscriptions(event_type)
    unsent = {}
    if consumers is not None:
        current = {subscription.consumer: subscription for subscription in subscribed}
        subscribed = [current[name] for name in consumers if name in current]
        unsent = {
            name: LookupError(f"{name} doesn't subscribe to {event_type} on this worker")
            for name in consumers
            if name not in current
        }
    elif not subscribed:
        logger.debug(
            "no consumer for %s v%s: event %s",
            event_type,
            version,
            envelope["id"],
            extra={"event_type": event_type, "event_version": version, "event_id": envelope["id"]},
        )
        return
    for subscription in subscribed:
        try:
            _send(subscription, envelope, event_type, version)
        except Exception as error:
            unsent[subscription.consumer] = error
    if unsent:
        _retry_or_park(self, envelope, unsent)


def _send(subscription: registry.Subscription, envelope: dict, event_type: str, version: int) -> None:
    """The envelope to the consumer's task, or a dead letter if the consumer doesn't take its version."""
    if version in subscription.accepts:
        consumer_task(subscription.consumer).apply_async(args=[envelope])
        return
    park(
        subscription.consumer,
        envelope,
        error=f"{subscription.consumer} takes {event_type} {subscription.versions}, not v{version}.",
        attempts=0,
    )


def _retry_or_park(task, envelope: dict, unsent: dict[str, Exception]) -> None:
    """Retry dispatch for the consumers it couldn't reach; park the event for them if it can't."""
    attempt, attempts = task.request.retries + 1, task.max_retries + 1
    for name, error in unsent.items():
        logger.warning(
            "dispatch couldn't send event %s to %s (attempt %s of %s): %r",
            envelope["id"],
            name,
            attempt,
            attempts,
            error,
            extra={"consumer": name, "event_id": envelope["id"], "attempt": attempt},
        )
    if attempt < attempts:
        try:
            raise task.retry(args=[envelope], kwargs={"consumers": sorted(unsent)}, countdown=backoff(attempt - 1))
        except Retry:
            raise
        except Exception as refused:
            why = f"the broker refused its retry: {refused!r}"
    else:
        why = f"it failed {attempt} times"
    failure = None
    for name, error in unsent.items():
        try:
            park_or_log(
                name,
                envelope,
                error=f"Dispatch couldn't send the event to {name}: {why}.\n{describe(error)}",
                attempts=0,
            )
        except Exception as lost:
            failure = failure or lost
    if failure is not None:
        raise failure
