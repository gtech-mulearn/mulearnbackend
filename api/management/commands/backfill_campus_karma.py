import datetime

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from api.dashboard.campus.campus_score.cache import FIRST_MONTH_KEY
from api.leaderboard.campus_score_board import (
    current_month, first_month, next_month, rebuild_month, refresh_cached_student_karma,
)


class Command(BaseCommand):
    help = (
        "Fill campus_monthly_karma month by month up to the current IST month, and "
        "organization.cached_student_karma. Safe to run again."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--from", dest="start", metavar="YYYY-MM",
            help="First month to fill. Default: the month of the first campus score award.",
        )

    def handle(self, *args, **options):
        if options["start"]:
            try:
                parsed = datetime.datetime.strptime(options["start"], "%Y-%m")
            except ValueError:
                raise CommandError("--from must look like 2026-12")
            month = (parsed.year, parsed.month)
        else:
            month = first_month()

        last = current_month()
        if month > last:
            raise CommandError("--from is in the future")

        while month <= last:
            colleges = rebuild_month(*month)
            self.stdout.write(f"{month[0]}-{month[1]:02}: {colleges} colleges")
            month = next_month(*month)

        refresh_cached_student_karma()
        cache.delete(FIRST_MONTH_KEY)
        self.stdout.write(self.style.SUCCESS("Backfill finished."))
