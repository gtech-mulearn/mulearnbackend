"""The alters this code needs, and which of them the database hasn't applied (issue 0052, ADR-040).

schema/REQUIRED lists the ids of the db-scripts alters this code needs. The applied-set runner
(db-scripts issue 0050) records every alter it applies in schema_migration, keyed by its id;
missing_schema_ids() reads that table and returns the required ids it doesn't hold. The runner
(db-scripts scripts/dbmigrate.py) creates the table the first time it runs on a database; until
then nothing can be checked: the result is empty and a warning is logged.

SCHEMA_CHECK decides what a missing id does. With warn (the default until the runner is on
production, issue 0051) it is only logged, and nothing about the check can stop the server. With
enforce the server refuses to start, and so does the deploy pre-flight: a missing id, a database
without schema_migration, or a database that can't be read all fail, since none of them shows the
schema is there.

`manage.py schema_check` runs the check before the server starts, and
`manage.py config_check --env-file <path> --schema` runs it in a deploy's pre-flight. Readiness
doesn't check the schema, and neither does any AppConfig.ready(), which must not query the
database (ADR-048).
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.db import DatabaseError, connections

log = logging.getLogger(__name__)

TABLE = "schema_migration"
WARN = "warn"
ENFORCE = "enforce"
MODES = (WARN, ENFORCE)

# An alter's name without .sql (alter-1.95, alter-2.00): the ids the db-scripts runner records.
# The date names dev-architecture used before 2026-12-15 were renumbered (db-scripts #121).
ALTER_ID = re.compile(r"^alter-\d+\.\d+$")


def required_file() -> Path:
    return Path(settings.BASE_DIR) / "schema" / "REQUIRED"


def required_ids(path: Path | None = None) -> list[str]:
    """The alter ids in schema/REQUIRED, in the file's order.

    Blank lines are skipped, and # starts a comment. Raises ValueError for a line that isn't an
    alter id and for an id listed twice."""
    path = path or required_file()
    ids: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        alter_id = line.split("#", 1)[0].strip()
        if not alter_id:
            continue
        if not ALTER_ID.match(alter_id):
            raise ValueError(f"{path.name} line {number}: {alter_id!r} isn't an alter id.")
        if alter_id in ids:
            raise ValueError(f"{path.name} line {number}: {alter_id} is listed twice.")
        ids.append(alter_id)
    return ids


def _applied(required: list[str], using: str) -> set[str] | None:
    """The required ids schema_migration records, or None when the table doesn't exist."""
    connection = connections[using]
    with connection.cursor() as cursor:
        if TABLE not in connection.introspection.table_names(cursor):
            return None
        marks = ", ".join(["%s"] * len(required))
        cursor.execute(f"SELECT id FROM {connection.ops.quote_name(TABLE)} WHERE id IN ({marks})", required)
        return {row[0] for row in cursor.fetchall()}


def missing_schema_ids(using: str = "default", required: list[str] | None = None) -> list[str]:
    """The required ids that schema_migration doesn't record, in schema/REQUIRED's order.

    Empty, with a warning logged, when the database has no schema_migration table yet."""
    required = required_ids() if required is None else required
    if not required:
        return []
    applied = _applied(required, using)
    if applied is None:
        log.warning("%s doesn't exist yet, so the alters in schema/REQUIRED can't be checked.", TABLE)
        return []
    return [alter_id for alter_id in required if alter_id not in applied]


@dataclass(frozen=True)
class SchemaCheck:
    mode: str
    missing: tuple[str, ...] = ()
    # Why the check couldn't tell whether the required alters are applied, or None if it could.
    unknown: str | None = None

    @property
    def passed(self) -> bool:
        """Whether the server may start: always with warn; with enforce, only when it's shown that
        every required alter is applied."""
        return self.mode == WARN or (not self.missing and self.unknown is None)

    def message(self) -> str:
        if self.missing:
            text = f"The database hasn't applied {len(self.missing)} alter(s) in schema/REQUIRED: " + ", ".join(
                self.missing
            )
        elif self.unknown:
            text = f"The alters in schema/REQUIRED couldn't be checked: {self.unknown}"
        else:
            return "The database has applied every alter in schema/REQUIRED."
        if self.mode == WARN:
            return f"{text} (SCHEMA_CHECK=warn, so the server starts anyway)."
        if self.missing:
            return f"{text}. SCHEMA_CHECK=enforce: apply them with the db-scripts runner, then start again."
        return f"{text}. SCHEMA_CHECK=enforce: the server starts only once the check can show every alter is applied."


def check(mode: str, using: str = "default", path: Path | None = None) -> SchemaCheck:
    """Run the check in ``mode`` (warn or enforce).

    With warn nothing raises: a broken schema/REQUIRED or an unreachable database is reported as
    unknown, and the result still passes. With enforce, only a database error is caught (as
    unknown, which fails): a broken schema/REQUIRED raises, since it's a bug in this code."""
    if mode not in MODES:
        raise ValueError(f"SCHEMA_CHECK must be one of {', '.join(MODES)}, not {mode!r}.")
    try:
        required = required_ids(path)
        if not required:
            return SchemaCheck(mode)
        applied = _applied(required, using)
    except DatabaseError as error:
        return SchemaCheck(mode, unknown=f"the database couldn't be read ({type(error).__name__}: {error})")
    except Exception as error:
        if mode == ENFORCE:
            raise
        return SchemaCheck(mode, unknown=f"{type(error).__name__}: {error}")
    if applied is None:
        return SchemaCheck(mode, unknown=f"the database has no {TABLE} table yet")
    return SchemaCheck(mode, missing=tuple(alter_id for alter_id in required if alter_id not in applied))
