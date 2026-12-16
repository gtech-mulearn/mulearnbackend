"""manage.py outbox_relay [--batch N] [--idle-seconds S]: send committed outbox events until stopped (issue 0061).

It runs relay_once (building_blocks/messaging/relay.py) in a loop:
- After a pass that sends nothing, it waits ``--idle-seconds`` (1 s) before the next.
- Every wait on the broker is bounded (relay.broker_connection), so a hung broker fails a send
  in seconds instead of holding a pass past its claim or past a stop.
- SIGTERM or SIGINT stops it cleanly: the pass in progress stops sending, marks what it sent,
  and the loop ends. Rows claimed but not sent are sent again, by any relay, once their claim
  expires, so stopping loses nothing.
- A pass that fails (the database away, say) is logged, and the next waits 1 s, doubling to
  30 s, with jitter. The relay never exits on its own.
- Once a minute it logs the outbox lag, the age of the oldest unpublished event; at 5 minutes,
  the paging threshold in docs/architecture/11-reliability-and-observability.md, as a warning.
  The log line stands in for the metric until OpenTelemetry is wired (issue 0043).

Several relays may run at once, one per node: claims use SKIP LOCKED.
"""

import logging
import random
import signal
import threading
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from building_blocks.messaging import relay

logger = logging.getLogger(__name__)

LAG_EVERY_SECONDS = 60
LAG_WARNING_SECONDS = 300
BACKOFF_START_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 30.0


def record_lag() -> float:
    """Log the outbox lag, as a warning from LAG_WARNING_SECONDS; return it."""
    lag = relay.outbox_lag_seconds()
    level = logging.WARNING if lag >= LAG_WARNING_SECONDS else logging.INFO
    logger.log(level, "outbox lag %.0f s", lag, extra={"metric": "outbox.lag_seconds", "value": lag})
    return lag


def backoff_seconds(failures: int) -> float:
    """The wait after ``failures`` failed passes in a row: half the cap, plus up to half again at random."""
    # The exponent is capped first: 2.0 ** 1024 overflows, and a long outage gets that far.
    cap = min(BACKOFF_MAX_SECONDS, BACKOFF_START_SECONDS * 2 ** min(failures - 1, 10))
    return cap / 2 + random.uniform(0, cap / 2)


class Command(BaseCommand):
    help = "Send committed outbox events to the broker until stopped (SIGTERM or SIGINT)."

    def add_arguments(self, parser):
        parser.add_argument("--batch", type=int, default=relay.DEFAULT_BATCH, help="Rows claimed per pass.")
        parser.add_argument("--idle-seconds", type=float, default=1.0, help="The wait after a pass that sends nothing.")

    def handle(self, *args, batch, idle_seconds, **options):
        if batch < 1:
            raise CommandError(f"--batch is at least 1, not {batch}.")
        if not idle_seconds > 0:
            raise CommandError(f"--idle-seconds is more than 0, not {idle_seconds}.")
        # Traces, metrics and error reports, each off until configured (issue 0043).
        from building_blocks.observability import otel, sentry

        otel.setup("relay")
        sentry.setup()
        stopping = threading.Event()
        previous = {sig: signal.signal(sig, lambda *_: stopping.set()) for sig in (signal.SIGTERM, signal.SIGINT)}
        logger.info("outbox relay started: %s rows a pass", batch)
        try:
            self._loop(batch, idle_seconds, stopping)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        logger.info("outbox relay stopped")
        self.stdout.write("Outbox relay stopped.")

    def _loop(self, batch: int, idle_seconds: float, stopping: threading.Event) -> None:
        failures = 0
        next_lag = time.monotonic()
        while not stopping.is_set():
            # A long-running process: drop a connection that broke or outlived CONN_MAX_AGE.
            close_old_connections()
            try:
                sent = relay.relay_once(batch, stop=stopping.is_set)
                if time.monotonic() >= next_lag:
                    record_lag()
                    next_lag = time.monotonic() + LAG_EVERY_SECONDS
            except Exception:
                failures += 1
                wait = backoff_seconds(failures)
                logger.exception("outbox relay pass failed (%s in a row); next pass in %.1f s", failures, wait)
                stopping.wait(wait)
                continue
            failures = 0
            if not sent:
                stopping.wait(idle_seconds)
