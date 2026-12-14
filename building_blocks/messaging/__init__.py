"""Messaging: integration events and the transactional outbox (ADR-005, ADR-035).

- events.py: IntegrationEvent, the one envelope every event is published in (issue 0060).
- outbox.py: publish(event), which adds the event to the outbox in the caller's transaction (issue 0059).
- models.py: the outbox, inbox, dead-letter and idempotency tables.
"""
