"""A JSON snapshot of a MySQL schema, read from information_schema, and the drift between two (issue 0055).

The models are all managed = False and db-scripts owns the schema (ADR-014). The parity tests
(tests/schema/) compare the models with the schema that schema/latest.sql builds. This compares
that schema with what a live database really has, so changes applied by hand are found
(ADR-040, decision 8).

- schema/latest.json is the snapshot of a database loaded from schema/latest.sql: tables,
  columns (type, nullability, default, collation), indexes and foreign keys. It records the
  SHA-256 of the latest.sql it came from, so a stale snapshot fails a unit test.
- read_snapshot() opens the connection, then runs four SELECT statements on information_schema
  inside read_only(), which refuses anything but one plain SELECT. It will run against production
  (issue 0056), so run it with a database user that can only SELECT as well.
- Not compared: column EXTRA (auto_increment, ON UPDATE CURRENT_TIMESTAMP), CHECK constraints,
  index sort order and visibility, table options (engine, table collation), views, triggers and
  routines. schema/README.md lists them.
"""

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / "schema" / "latest.json"
VENDORED_SQL = ROOT / "schema" / "latest.sql"

TABLES_SQL = (
    "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'"
)
COLUMNS_SQL = (
    "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE,"
    " COLUMN_DEFAULT, COLLATION_NAME"
    " FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"
)
INDEXES_SQL = (
    "SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME, SUB_PART, INDEX_TYPE, EXPRESSION"
    " FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE()"
    " ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
)
FOREIGN_KEYS_SQL = (
    "SELECT k.TABLE_NAME, k.CONSTRAINT_NAME, k.COLUMN_NAME, k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME,"
    " r.UPDATE_RULE, r.DELETE_RULE"
    " FROM information_schema.KEY_COLUMN_USAGE k"
    " JOIN information_schema.REFERENTIAL_CONSTRAINTS r"
    " ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.TABLE_NAME = k.TABLE_NAME"
    " AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME"
    " WHERE k.TABLE_SCHEMA = DATABASE() AND k.REFERENCED_TABLE_NAME IS NOT NULL"
    " ORDER BY k.TABLE_NAME, k.CONSTRAINT_NAME, k.ORDINAL_POSITION"
)


class WriteRefused(RuntimeError):
    """A statement other than SELECT was sent while reading the schema."""


class NotMySQL(RuntimeError):
    """The connection isn't MySQL, so there is no information_schema to read."""


# A statement that starts with SELECT can still write or lock: a second statement after a
# semicolon (mysqlclient allows several), SELECT ... INTO (a variable or a file), and locking reads.
_WRITES_OR_LOCKS = re.compile(r";|\bINTO\b|\bFOR\s+(UPDATE|SHARE)\b|\bLOCK\s+IN\s+SHARE\s+MODE\b", re.IGNORECASE)


def _refuse_writes(execute, sql, params, many, context):
    statement = str(sql).strip()
    if statement.endswith(";"):
        statement = statement[:-1]
    if not statement.upper().startswith("SELECT") or _WRITES_OR_LOCKS.search(statement):
        raise WriteRefused(f"Reading the schema runs plain SELECT statements only; refused: {str(sql)[:80]!r}")
    return execute(sql, params, many, context)


@contextmanager
def read_only(connection):
    """Refuse every statement sent through ``connection`` that isn't one plain SELECT: no second
    statement, no SELECT ... INTO and no locking read (FOR UPDATE, FOR SHARE, LOCK IN SHARE MODE).

    The connection must already be open: opening one sends Django's own SET statements
    (init_connection_state), which this would refuse.
    """
    with connection.execute_wrapper(_refuse_writes):
        yield


def build_snapshot(run) -> dict:
    """Assemble a snapshot from ``run(sql) -> rows`` for the four information_schema queries."""
    tables = {row[0]: {"columns": {}, "indexes": {}, "foreign_keys": {}} for row in run(TABLES_SQL)}
    for table, name, type_, data_type, max_length, nullable, default, collation in run(COLUMNS_SQL):
        if table in tables:
            tables[table]["columns"][name] = {
                "type": type_,
                "data_type": data_type,
                "max_length": max_length,
                "nullable": nullable == "YES",
                "default": default,
                "collation": collation,
            }
    for table, name, non_unique, column, sub_part, index_type, expression in run(INDEXES_SQL):
        if table not in tables:
            continue
        part = f"({expression})" if column is None else (f"{column}({sub_part})" if sub_part else column)
        index = tables[table]["indexes"].setdefault(
            name, {"unique": not int(non_unique), "type": index_type, "columns": []}
        )
        index["columns"].append(part)
    for table, name, column, referenced_table, referenced_column, on_update, on_delete in run(FOREIGN_KEYS_SQL):
        if table not in tables:
            continue
        key = tables[table]["foreign_keys"].setdefault(
            name,
            {
                "columns": [],
                "references": referenced_table,
                "referenced_columns": [],
                "on_update": on_update,
                "on_delete": on_delete,
            },
        )
        key["columns"].append(column)
        key["referenced_columns"].append(referenced_column)
    return {"tables": tables}


def read_snapshot(connection) -> dict:
    """The snapshot of the database ``connection`` is connected to. Read-only."""
    if connection.vendor != "mysql":
        raise NotMySQL(f"The schema snapshot reads MySQL's information_schema; this database is {connection.vendor}.")
    # Opened first, so Django's SET statements on connecting run before the guard is in place.
    connection.ensure_connection()
    with read_only(connection), connection.cursor() as cursor:

        def run(sql):
            cursor.execute(sql)
            return cursor.fetchall()

        return build_snapshot(run)


def vendored_sql_sha256(path: Path = VENDORED_SQL) -> str:
    """The SHA-256 of a schema file, with line endings normalised, as checkouts differ (autocrlf)."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load(path: Path) -> dict:
    with Path(path).open(encoding="utf-8") as file:
        return json.load(file)


def _render(value, indent: int = 0) -> str:
    """JSON with one line per record (a column, an index, a foreign key), so a diff shows each change."""
    if not isinstance(value, dict) or not value or not all(isinstance(item, dict) for item in value.values()):
        return json.dumps(value, sort_keys=True)
    inner = " " * (indent + 1)
    items = [f"{inner}{json.dumps(key)}: {_render(value[key], indent + 1)}" for key in sorted(value)]
    return "{\n" + ",\n".join(items) + "\n" + " " * indent + "}"


def dump(snapshot: dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_render(snapshot) + "\n", encoding="utf-8")


_KINDS = {
    "missing": "in the snapshot, not in the database",
    "extra": "in the database, not in the snapshot",
    "changed": "differs from the snapshot",
    "renamed": "named differently in the database",
}


@dataclass(frozen=True, order=True)
class Drift:
    table: str
    kind: str  # missing_|extra_|changed_|renamed_ + table, column, index or foreign_key
    name: str
    detail: str

    def describe(self) -> str:
        change, _, part = self.kind.partition("_")
        what = " ".join(filter(None, [change, part.replace("_", " "), self.name]))
        detail = f": {self.detail}" if self.detail else ""
        return f"{self.table}: {what}{detail} ({_KINDS[change]})"

    def as_dict(self) -> dict:
        return asdict(self)


def _describe(part: str, value: dict) -> str:
    if part == "columns":
        return f"{value['type']} {'NULL' if value['nullable'] else 'NOT NULL'}"
    if part == "indexes":
        unique = "UNIQUE " if value["unique"] else ""
        return f"{unique}{value['type']} ({', '.join(value['columns'])})"
    columns, referenced = ", ".join(value["columns"]), ", ".join(value["referenced_columns"])
    return f"({columns}) -> {value['references']} ({referenced})"


_DERIVED = ("data_type", "max_length")  # both follow from a column's type


def _changes(expected: dict, actual: dict) -> str:
    keys = sorted(set(expected) | set(actual))
    if expected.get("type") != actual.get("type"):
        keys = [key for key in keys if key not in _DERIVED]
    return "; ".join(
        f"{key}: expected {expected.get(key)!r}, found {actual.get(key)!r}"
        for key in keys
        if expected.get(key) != actual.get(key)
    )


_PARTS = {"columns": "column", "indexes": "index", "foreign_keys": "foreign_key"}


def _compare_part(table: str, part: str, left: dict, right: dict) -> list[Drift]:
    singular = _PARTS[part]
    missing, extra = sorted(set(left) - set(right)), sorted(set(right) - set(left))
    found = []
    if part != "columns":
        # An index or foreign key with the same definition under another name is a rename. A
        # column's name is part of what code depends on, so a renamed column stays missing + extra.
        for old in list(missing):
            new = next((name for name in extra if right[name] == left[old]), None)
            if new is not None:
                missing.remove(old)
                extra.remove(new)
                found.append(Drift(table, f"renamed_{singular}", new, f"was {old}: {_describe(part, left[old])}"))
    found += [Drift(table, f"missing_{singular}", name, _describe(part, left[name])) for name in missing]
    found += [Drift(table, f"extra_{singular}", name, _describe(part, right[name])) for name in extra]
    for name in set(left) & set(right):
        if left[name] != right[name]:
            found.append(Drift(table, f"changed_{singular}", name, _changes(left[name], right[name])))
    return found


def compare(expected: dict, actual: dict) -> list[Drift]:
    """Every difference between the ``expected`` snapshot and the ``actual`` one, sorted."""
    want, have = expected["tables"], actual["tables"]
    found = [Drift(table, "missing_table", "", "") for table in set(want) - set(have)]
    found += [Drift(table, "extra_table", "", "") for table in set(have) - set(want)]
    for table in set(want) & set(have):
        for part in _PARTS:
            found += _compare_part(table, part, want[table].get(part, {}), have[table].get(part, {}))
    return sorted(found)
