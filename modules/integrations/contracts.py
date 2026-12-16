"""Every DTO and every versioned event of this module is defined here.

A leaf: it imports only the standard library, building_blocks.messaging.events and domain/values.py."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Heartbeat:
    """What a service client last reported about its own work (issue 0101).

    ``processed`` counts the events it finished in the last ``window_seconds`` (karma recorded, not
    messages seen), ``channel_activity`` the messages it saw in its channels over the same window.
    """

    client: str
    processed: int
    channel_activity: int
    window_seconds: int
    received_at: datetime
