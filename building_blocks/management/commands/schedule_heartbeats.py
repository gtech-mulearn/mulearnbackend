"""manage.py schedule_heartbeats: how long since each beat entry last succeeded (issue 0067).

The schedule heartbeat, read from schedule_run, until OpenTelemetry (issue 0043) exports the same
numbers (building_blocks.scheduling.heartbeats) as a gauge. A schedule is late after more than two
intervals without a success. Exits 1 if any is late, so a cron monitor can alert on it. Read-only.
"""

import json

from django.conf import settings
from django.core.management.base import BaseCommand

from building_blocks.scheduling import heartbeats


def describe(heartbeat: dict) -> str:
    since, interval = heartbeat["seconds_since_success"], heartbeat["interval_seconds"]
    last = "no success recorded" if since is None else f"last success {since:.0f} s ago"
    every = "" if interval is None else f", every {interval:.0f} s"
    return f"{heartbeat['schedule']}: {last}{every}{', LATE' if heartbeat['late'] else ''}"


class Command(BaseCommand):
    help = "Seconds since each beat entry's last success. Exits 1 if any is more than two intervals late."

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text", help="The report format.")

    def handle(self, *args, format, **options):
        found = heartbeats(settings.CELERY_BEAT_SCHEDULE)
        if format == "json":
            self.stdout.write(json.dumps(found, indent=1))
        else:
            for heartbeat in found:
                self.stdout.write(describe(heartbeat))
        late = [heartbeat["schedule"] for heartbeat in found if heartbeat["late"]]
        if late:
            self.stderr.write(f"{len(late)} schedule(s) late: {', '.join(late)}.")
            raise SystemExit(1)
