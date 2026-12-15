"""Tasks the broker refused, kept in the outbox until dispatch sends them (issue 0069, ADR-041).

safe_enqueue (building_blocks/tasks.py) sends a legacy task once its transaction commits. If the
broker refuses it, store() adds an internal.task_enqueue row to the outbox instead, with the
task's name and arguments, in a transaction of its own. The relay sends that row to dispatch like
any event, and dispatch sends the task (send):

- **Dispatch sends it itself.** No consumer subscribes to internal.task_enqueue; the task goes to
  its own queue, as if .delay() had sent it.
- **At least once.** A relay or dispatch that crashes after sending sends the task again, as with
  any event; the copy has the same arguments. A legacy task that isn't idempotent can then repeat
  its effect, as when the broker delivers a message twice.
- **A send dispatch can't make** (the broker again, or a worker without the task during a deploy)
  is retried, then parked as a dead letter for the consumer TASK_ENQUEUE, with the alert. Replaying
  that letter sends the task and resolves the letter (replay.py).
- **Not an integration event.** No module reads it, so the payload rules for events
  (tests/architecture/test_event_payloads.py) don't apply: the row carries the task's arguments,
  as the broker message would have, until the outbox purge deletes it 30 days after it is sent.
"""

import dataclasses

from django.db import transaction

from building_blocks.messaging import outbox
from building_blocks.messaging.events import IntegrationEvent


@dataclasses.dataclass(frozen=True)
class TaskEnqueue(IntegrationEvent):
    EVENT_TYPE = "internal.task_enqueue"
    VERSION = 1
    PRODUCER = "internal"

    task: str
    args: list
    kwargs: dict


# The short type, and the consumer a dead letter names when dispatch can't send the task.
TASK_ENQUEUE = TaskEnqueue.EVENT_TYPE


def store(task_name: str, args: list, kwargs: dict) -> str:
    """Add the task to the outbox, in a transaction of its own; return the row's event id."""
    event = TaskEnqueue(aggregate_type="task", aggregate_id=task_name, task=task_name, args=args, kwargs=kwargs)
    with transaction.atomic():
        outbox.publish(event)
    return event.event_id


def task_name(envelope: dict) -> str:
    return envelope["data"]["task"]


def send(app, envelope: dict) -> None:
    """Send the task an internal.task_enqueue envelope names, with its arguments, on its own queue.
    NotRegistered (a KeyError) if this worker has no task of that name."""
    data = envelope["data"]
    app.tasks[data["task"]].apply_async(args=data["args"], kwargs=data["kwargs"])
