"""manage.py schema_drift: compare a live database's schema with schema/latest.json (issue 0055).

Reads the connected database's information_schema with SELECT statements only (any other
statement is refused), compares it with the snapshot of the vendored schema, and prints every
difference.

Exit codes: 0 no differences, 1 differences found, 2 the command couldn't compare (no snapshot,
a database that isn't MySQL, a database error, bad arguments).

    manage.py schema_drift                       # text report
    manage.py schema_drift --format json         # for automation
    manage.py schema_drift --export schema/latest.json
        # refresh the snapshot, against a database freshly loaded from schema/latest.sql only

Run it with a database user that has SELECT only, as the scheduled run against production
(issue 0056) will.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections

from building_blocks.persistence import schema_snapshot as snap

ERROR = 2  # drift exits 1


class Command(BaseCommand):
    help = (
        "Compare the connected database's schema with schema/latest.json. Read-only."
        " Exits 0 with no differences, 1 with differences, 2 on an error."
    )

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text", help="The report format.")
        parser.add_argument("--snapshot", default=str(snap.SNAPSHOT), help="The snapshot to compare with.")
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS, help="The database alias to read.")
        parser.add_argument(
            "--export",
            metavar="PATH",
            help="Write the connected database's snapshot to PATH instead of comparing. Use it only on a"
            " database loaded from schema/latest.sql.",
        )

    def handle(self, *args, format, snapshot, database, export, **options):
        connection = connections[database]
        if export:
            actual = self._read(connection)
            source = {"file": "schema/latest.sql", "sha256": snap.vendored_sql_sha256()}
            snap.dump({"source": source, **actual}, Path(export))
            self.stdout.write(f"Wrote the snapshot of {len(actual['tables'])} tables to {export}.")
            return

        path = Path(snapshot)
        if not path.is_file():
            raise CommandError(f"No snapshot at {path}.", returncode=ERROR)
        expected = snap.load(path)
        actual = self._read(connection)
        differences = snap.compare(expected, actual)
        name = connection.settings_dict.get("NAME")

        if format == "json":
            report = {
                "database": name,
                "snapshot": str(path),
                "count": len(differences),
                "differences": [difference.as_dict() for difference in differences],
            }
            self.stdout.write(json.dumps(report, indent=2))
        elif differences:
            self.stdout.write(f"Schema drift: database {name} compared with {path}")
            for difference in differences:
                self.stdout.write(f"  {difference.describe()}")
            self.stdout.write(f"{len(differences)} difference(s).")
        else:
            self.stdout.write(f"No differences: database {name} matches {path} ({len(actual['tables'])} tables).")
        if differences:
            raise SystemExit(1)

    @staticmethod
    def _read(connection) -> dict:
        try:
            return snap.read_snapshot(connection)
        except (snap.NotMySQL, DatabaseError) as error:
            raise CommandError(f"Couldn't read the schema: {error}", returncode=ERROR) from error
