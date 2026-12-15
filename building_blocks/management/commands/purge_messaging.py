"""manage.py purge_messaging [--dry-run]: delete published outbox rows and inbox rows older than 30 days (issue 0063).

The beat runs the same purge daily on the bulk queue (building_blocks/messaging/retention.py, which
says exactly what each statement deletes). By hand it has no time budget: it runs until nothing
old is left, 5,000 rows a batch with a short pause between batches. Stopping it midway is safe,
since each batch commits on its own. --dry-run counts what it would delete.
"""

from django.core.management.base import BaseCommand

from building_blocks.messaging import retention


class Command(BaseCommand):
    help = "Delete published outbox rows and inbox rows older than 30 days, 5,000 at a time."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count what would be deleted, and delete nothing.")

    def handle(self, *args, dry_run, **options):
        result = retention.purge(dry_run=dry_run)
        verb = "Would delete" if dry_run else "Deleted"
        for table, count in result.deleted.items():
            self.stdout.write(f"{verb} {count} {table} rows older than {result.cutoff:%Y-%m-%d %H:%M:%S} UTC.")
