"""Messaging: integration events and the transactional outbox (ADR-005, ADR-035).

- events.py: IntegrationEvent, the one envelope every event is published in (issue 0060).
- outbox.py: publish(event), which adds the event to the outbox in the caller's transaction (issue 0059).
- relay.py: relay_once(), which sends committed outbox rows to the broker; manage.py outbox_relay runs it (issue 0061).
- dispatch.py: the task the relay sends each event to, and the queue each event type goes on (issue 0061). It
  sends the event on to each consumer of its type (issue 0062).
- registry.py: subscribe(), which records the event types and versions a consumer takes (issue 0062).
- consumer.py: @consumer, a consumer's task: the inbox, retries and dead letters (issue 0062).
- enqueue.py: tasks the broker refused, kept in the outbox for dispatch to send (safe_enqueue, issue 0069).
- models.py: the outbox, inbox, dead-letter and idempotency tables.
"""
