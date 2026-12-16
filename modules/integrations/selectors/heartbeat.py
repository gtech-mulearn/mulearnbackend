"""Read a service client's latest heartbeat (issue 0101)."""

from datetime import datetime

from modules.integrations.contracts import Heartbeat
from modules.integrations.data import heartbeats


def last_heartbeat(client: str) -> Heartbeat | None:
    """``client``'s latest heartbeat, or None if it sent none in the last week, or if what is kept
    isn't in the shape this code writes (one kept by an older release)."""
    kept = heartbeats.load(client)
    if kept is None:
        return None
    try:
        return Heartbeat(
            client=client,
            processed=kept["processed"],
            channel_activity=kept["channelActivity"],
            window_seconds=kept["windowSeconds"],
            received_at=datetime.fromisoformat(kept["receivedAt"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
