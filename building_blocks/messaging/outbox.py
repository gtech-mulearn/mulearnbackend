"""Publishing through the transactional outbox (issues 0059 and 0060, ADR-005).

An event is a row in outbox_event, inserted in the transaction that makes the change it reports:
both commit or neither does. The relay (issue 0061) delivers committed rows.

Modules publish with outbox.publish(event). publish_raw is the layer underneath, for an envelope
that is already built; modules never call it.
"""

import uuid

from django.db import transaction

from building_blocks.messaging.events import IntegrationEvent, parse_time
from building_blocks.messaging.models import OutboxEvent


class NotInTransaction(RuntimeError):
    """An event published outside transaction.atomic() could commit without the change it reports,
    or report a change that rolled back. A programming error, not a DomainError."""


def is_canonical_uuid(value) -> bool:
    """outbox_event.event_id is ascii_bin, so 'A1…' and 'a1…' would be two events."""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def publish(event: IntegrationEvent, *, causation_id: str | None = None) -> None:
    """Add event to the outbox, in the current transaction.

    causation_id is the id of the event being handled, when a consumer publishes."""
    envelope = event.to_envelope(causation_id=causation_id)
    publish_raw(type=event.EVENT_TYPE, source=envelope["source"], subject=envelope["subject"], envelope=envelope)


def publish_raw(*, type: str, source: str, subject: str, envelope: dict) -> None:
    """Insert one outbox row. type is the short EVENT_TYPE; envelope["id"] becomes event_id."""
    if not transaction.get_connection().in_atomic_block:
        raise NotInTransaction("publish inside transaction.atomic() (a @command runs in one)")
    event_id = envelope.get("id")
    if not is_canonical_uuid(event_id):
        raise ValueError(f"the envelope's id must be a lowercase, hyphenated UUID, not {event_id!r}")
    OutboxEvent.objects.create(
        event_id=event_id,
        type=type,
        source=source,
        subject=subject,
        envelope=envelope,
        occurred_at=parse_time(envelope["time"]),
    )
