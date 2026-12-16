"""Record a service client's heartbeat (issue 0101, docs/architecture/modules/integrations.md#heartbeat).

Each heartbeat is measured, exported when OpenTelemetry is on (building_blocks/observability/otel.py)
and labelled by the client's name:

- ``bot_heartbeats``: one per heartbeat;
- ``bot_events_processed``: the events it finished, so a client that runs but records nothing shows;
- ``bot_channel_activity``: the messages it saw, so "nothing processed" is told apart from "nothing
  to process";
- ``bot_last_heartbeat``: when this process last received one, as Unix time, so a client that goes
  silent shows.

Every web process keeps its own. Counts add up across them; the latest heartbeat is the largest
``bot_last_heartbeat`` any process reports. That gauge, not the heartbeat counter, is what the
"silent" alert reads: a process that has just started loses the first count it exports, as
Prometheus takes it as the series' starting point, so after a deploy the counters undercount.

The latest heartbeat per client is also kept on the state cache (data/heartbeats.py) for
last_heartbeat(), as a best effort: a state cache that can't be reached costs that copy, never the
measurements or the bot's answer. Of two heartbeats saved at once, the one received later is kept,
whichever is saved last, unless the other save holds the client for long; this one is then dropped
with a warning (data/heartbeats.py).
"""

import logging

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from building_blocks import clock
from modules.integrations.contracts import Heartbeat
from modules.integrations.data import heartbeats as kept

logger = logging.getLogger(__name__)

# When this process last received a heartbeat from each client, as Unix time.
_last_received: dict[str, float] = {}


def _observe_last_received(options: CallbackOptions):
    return [Observation(at, {"client": client}) for client, at in list(_last_received.items())]


_meter = metrics.get_meter("modules.integrations")
heartbeats = _meter.create_counter("bot_heartbeats", unit="{heartbeat}", description="Heartbeats a bot sent.")
events_processed = _meter.create_counter(
    "bot_events_processed", unit="{event}", description="Events a bot finished, by its own count."
)
channel_activity = _meter.create_counter(
    "bot_channel_activity", unit="{message}", description="Messages a bot saw in its channels."
)
last_received = _meter.create_observable_gauge(
    "bot_last_heartbeat",
    callbacks=[_observe_last_received],
    unit="s",
    description="When this process last received a heartbeat from a bot, as Unix time.",
)


def record_heartbeat(
    client: str, processed: int, channel_activity_count: int, window_seconds: int, *, dry_run: bool = False
) -> Heartbeat:
    """Measure ``client``'s heartbeat and keep it as its latest. Counts are never negative.

    With ``dry_run`` (an X-Dry-Run call) it is checked and answered, but nothing is measured or kept.
    """
    if min(processed, channel_activity_count) < 0 or window_seconds <= 0:
        raise ValueError("A heartbeat's counts are 0 or more and its window positive.")
    beat = Heartbeat(
        client=client,
        processed=processed,
        channel_activity=channel_activity_count,
        window_seconds=window_seconds,
        received_at=clock.now(),
    )
    if dry_run:
        return beat
    labels = {"client": client}
    heartbeats.add(1, labels)
    events_processed.add(processed, labels)
    channel_activity.add(channel_activity_count, labels)
    _last_received[client] = beat.received_at.timestamp()
    fields = {
        "processed": processed,
        "channelActivity": channel_activity_count,
        "windowSeconds": window_seconds,
        "receivedAt": beat.received_at.isoformat(),
    }
    try:
        outcome = kept.save(client, fields)
    except Exception:  # the cache backend's own errors (a connection refused, a timeout) vary by backend
        logger.warning("Could not keep %s's latest heartbeat on the state cache", client, exc_info=True)
    else:
        if outcome == kept.BUSY:
            logger.warning("Could not keep %s's latest heartbeat: another save held it throughout", client)
        elif outcome == kept.STALE:
            logger.debug("Kept %s's heartbeat received later, not this one", client)
    return beat
