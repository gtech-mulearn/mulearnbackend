"""manage.py schema_check: refuse to start without the alters this code needs (issue 0052).

Run before the server starts (the compose entrypoints). It reads schema/REQUIRED and the
database's schema_migration table, and SCHEMA_CHECK decides the outcome:

- warn (the default): reports what's missing and exits 0, whatever happens, so it never stops
  the server;
- enforce: exits 1, naming the missing ids, unless it's shown that every required alter is
  applied.
"""

import logging

from django.conf import settings
from django.core.management.base import BaseCommand

from building_blocks.health import schema

log = logging.getLogger("building_blocks.health.schema")


class Command(BaseCommand):
    help = "Check the database has applied every alter in schema/REQUIRED. SCHEMA_CHECK=enforce exits 1 if not."
    # Django's system checks are runserver's to report. Run here, a failing one would exit 1 before
    # handle() starts, even with warn, and the entrypoint's && would never reach the server.
    requires_system_checks = []

    def handle(self, *args, **options):
        mode = settings.SCHEMA_CHECK
        try:
            result = schema.check(mode)
        except Exception:
            if mode == schema.ENFORCE:
                raise
            # warn must never stop the server, whatever went wrong.
            log.exception("The schema check failed; SCHEMA_CHECK=warn, so the server starts anyway.")
            return
        if result.passed and not result.missing and result.unknown is None:
            self.stdout.write(result.message())
            return
        log.warning(result.message())
        self.stderr.write(result.message())
        if not result.passed:
            raise SystemExit(1)
