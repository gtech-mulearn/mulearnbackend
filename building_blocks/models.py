"""The building blocks' tables. Django registers the models it finds here.

Every model is managed = False: db-scripts owns the DDL, and tests/schema/test_model_parity.py
checks each model against the vendored schema.
"""

from building_blocks.messaging.models import DeadLetter, IdempotencyRecord, InboxRecord, OutboxEvent

__all__ = ["DeadLetter", "IdempotencyRecord", "InboxRecord", "OutboxEvent"]
