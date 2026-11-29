"""The schema snapshot and its comparison, on the unit tier (issue 0055). No MySQL is touched."""

import contextlib
import functools
import json

import pytest
from django.db import connection

from building_blocks.persistence import schema_snapshot as snap
from building_blocks.persistence.schema_snapshot import Drift


def column(type_="varchar(36)", nullable=False, default=None, collation="utf8mb4_0900_ai_ci"):
    data_type = type_.split("(")[0].split(" ")[0]
    max_length = int(type_.split("(")[1].rstrip(")")) if data_type in ("varchar", "char") else None
    return {
        "type": type_,
        "data_type": data_type,
        "max_length": max_length,
        "nullable": nullable,
        "default": default,
        "collation": collation if max_length else None,
    }


def schema(**changes):
    """Two tables: user, and role with a foreign key to user. Keyword arguments replace parts."""
    tables = {
        "user": {
            "columns": {"id": column(), "email": column("varchar(200)")},
            "indexes": {"PRIMARY": {"unique": True, "type": "BTREE", "columns": ["id"]}},
            "foreign_keys": {},
        },
        "role": {
            "columns": {"id": column(), "created_by": column()},
            "indexes": {
                "PRIMARY": {"unique": True, "type": "BTREE", "columns": ["id"]},
                "role_ibfk_1": {"unique": False, "type": "BTREE", "columns": ["created_by"]},
            },
            "foreign_keys": {
                "role_ibfk_1": {
                    "columns": ["created_by"],
                    "references": "user",
                    "referenced_columns": ["id"],
                    "on_update": "RESTRICT",
                    "on_delete": "CASCADE",
                }
            },
        },
    }
    for path, value in changes.items():
        table, part, name = path.split("__")
        if value is None:
            del tables[table][part][name]
        else:
            tables[table][part][name] = value
    return {"tables": tables}


# --- compare ---


def test_identical_schemas_have_no_differences():
    assert snap.compare(schema(), schema()) == []


def test_an_extra_index_in_the_database_is_reported():
    # The acceptance case: an index added by hand to the database, not to db-scripts.
    actual = schema(user__indexes__idx_user_email={"unique": False, "type": "BTREE", "columns": ["email"]})

    assert snap.compare(schema(), actual) == [Drift("user", "extra_index", "idx_user_email", "BTREE (email)")]


def test_a_missing_index_is_reported():
    actual = schema(role__indexes__role_ibfk_1=None)

    assert snap.compare(schema(), actual) == [Drift("role", "missing_index", "role_ibfk_1", "BTREE (created_by)")]


def test_a_changed_index_names_what_changed():
    actual = schema(user__indexes__PRIMARY={"unique": True, "type": "BTREE", "columns": ["id", "email(10)"]})

    assert snap.compare(schema(), actual) == [
        Drift("user", "changed_index", "PRIMARY", "columns: expected ['id'], found ['id', 'email(10)']")
    ]


def test_extra_and_missing_tables_are_reported_once_each():
    expected = schema()
    actual = schema()
    actual["tables"]["scratch"] = actual["tables"].pop("role")

    assert snap.compare(expected, actual) == [
        Drift("role", "missing_table", "", ""),
        Drift("scratch", "extra_table", "", ""),
    ]


def test_extra_and_missing_columns_are_reported():
    actual = schema(user__columns__email=None, user__columns__phone=column("varchar(15)", nullable=True))

    assert snap.compare(schema(), actual) == [
        Drift("user", "extra_column", "phone", "varchar(15) NULL"),
        Drift("user", "missing_column", "email", "varchar(200) NOT NULL"),
    ]


def test_a_changed_column_lists_every_changed_property():
    changed = column("varchar(255)", nullable=True, default="x", collation="utf8mb4_bin")
    actual = schema(user__columns__email=changed)

    [drift] = snap.compare(schema(), actual)

    assert (drift.table, drift.kind, drift.name) == ("user", "changed_column", "email")
    assert "type: expected 'varchar(200)', found 'varchar(255)'" in drift.detail
    assert "nullable: expected False, found True" in drift.detail
    assert "default: expected None, found 'x'" in drift.detail
    assert "collation: expected 'utf8mb4_0900_ai_ci', found 'utf8mb4_bin'" in drift.detail
    # data_type and max_length follow from type, so they aren't repeated.
    assert "max_length" not in drift.detail


def test_a_derived_property_is_reported_when_the_type_is_the_same():
    changed = dict(column("varchar(200)"), max_length=50)
    [drift] = snap.compare(schema(), schema(user__columns__email=changed))

    assert drift.detail == "max_length: expected 200, found 50"


def test_an_index_with_the_same_definition_under_another_name_is_a_rename():
    expected = schema()
    actual = schema(role__indexes__role_ibfk_1=None)
    actual["tables"]["role"]["indexes"]["role_created_by_fk"] = expected["tables"]["role"]["indexes"]["role_ibfk_1"]

    assert snap.compare(expected, actual) == [
        Drift("role", "renamed_index", "role_created_by_fk", "was role_ibfk_1: BTREE (created_by)")
    ]


def test_a_foreign_key_with_the_same_definition_under_another_name_is_a_rename():
    expected = schema()
    key = expected["tables"]["role"]["foreign_keys"]["role_ibfk_1"]
    actual = schema(role__foreign_keys__role_ibfk_1=None, role__foreign_keys__role_created_by_fk=key)

    [drift] = snap.compare(expected, actual)

    assert drift == Drift(
        "role", "renamed_foreign_key", "role_created_by_fk", "was role_ibfk_1: (created_by) -> user (id)"
    )
    assert drift.describe() == (
        "role: renamed foreign key role_created_by_fk: was role_ibfk_1: (created_by) -> user (id)"
        " (named differently in the database)"
    )


def test_foreign_key_changes_are_reported():
    changed = dict(schema()["tables"]["role"]["foreign_keys"]["role_ibfk_1"], on_delete="RESTRICT")
    actual = schema(role__foreign_keys__role_ibfk_1=changed, role__foreign_keys__role_fk_extra=changed)

    assert snap.compare(schema(), actual) == [
        Drift("role", "changed_foreign_key", "role_ibfk_1", "on_delete: expected 'CASCADE', found 'RESTRICT'"),
        Drift("role", "extra_foreign_key", "role_fk_extra", "(created_by) -> user (id)"),
    ]


def test_a_drift_describes_itself_and_converts_to_json():
    drift = Drift("user", "extra_index", "idx_user_email", "BTREE (email)")

    assert drift.describe() == "user: extra index idx_user_email: BTREE (email) (in the database, not in the snapshot)"
    assert drift.as_dict() == {
        "table": "user",
        "kind": "extra_index",
        "name": "idx_user_email",
        "detail": "BTREE (email)",
    }


# --- build_snapshot: assembling information_schema rows ---

ROWS = {
    snap.TABLES_SQL: [("user",), ("role",)],
    snap.COLUMNS_SQL: [
        ("role", "id", "varchar(36)", "varchar", 36, "NO", None, "utf8mb4_0900_ai_ci"),
        ("role", "created_by", "varchar(36)", "varchar", 36, "NO", None, "utf8mb4_0900_ai_ci"),
        ("user", "id", "varchar(36)", "varchar", 36, "NO", None, "utf8mb4_0900_ai_ci"),
        ("user", "email", "varchar(200)", "varchar", 200, "NO", None, "utf8mb4_0900_ai_ci"),
        ("user_view", "id", "varchar(36)", "varchar", 36, "NO", None, "utf8mb4_0900_ai_ci"),
    ],
    snap.INDEXES_SQL: [
        ("role", "PRIMARY", 0, "id", None, "BTREE", None),
        ("role", "role_ibfk_1", 1, "created_by", None, "BTREE", None),
        ("user", "PRIMARY", 0, "id", None, "BTREE", None),
        ("user", "idx_email_prefix", 1, "id", None, "BTREE", None),
        ("user", "idx_email_prefix", 1, "email", 10, "BTREE", None),
        ("user", "idx_lower_email", 1, None, None, "BTREE", "lower(`email`)"),
    ],
    snap.FOREIGN_KEYS_SQL: [
        ("role", "role_ibfk_1", "created_by", "user", "id", "RESTRICT", "CASCADE"),
    ],
}


def run(sql):
    return ROWS[sql]


def test_build_snapshot_assembles_the_rows():
    built = snap.build_snapshot(run)
    expected = schema(
        user__indexes__idx_email_prefix={"unique": False, "type": "BTREE", "columns": ["id", "email(10)"]},
        user__indexes__idx_lower_email={"unique": False, "type": "BTREE", "columns": ["(lower(`email`))"]},
    )

    assert built == expected


def test_build_snapshot_keeps_base_tables_only():
    assert set(snap.build_snapshot(run)["tables"]) == {"user", "role"}


def test_every_query_is_a_select():
    for sql in ROWS:
        assert sql.lstrip().upper().startswith("SELECT")


# --- read-only guard ---


@pytest.mark.django_db
def test_the_read_only_guard_allows_selects():
    with snap.read_only(connection), connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE drift_probe (a int)",
        "  insert into role (id) values ('x')",
        "SET SESSION x = 1",
        "WITH x AS (SELECT 1) DELETE FROM role",
        # Each starts with SELECT, but writes or locks.
        "SELECT 1; CREATE TABLE drift_probe (a int)",
        "SELECT 1;DROP TABLE role;",
        "SELECT id FROM role FOR UPDATE",
        "select id from role for  share",
        "SELECT id FROM role LOCK IN SHARE MODE",
        "SELECT id INTO @x FROM role",
        "SELECT id FROM role INTO OUTFILE '/tmp/x'",
    ],
)
def test_the_read_only_guard_refuses_anything_else(sql):
    with snap.read_only(connection), connection.cursor() as cursor, pytest.raises(snap.WriteRefused):
        cursor.execute(sql)


@pytest.mark.django_db
def test_the_read_only_guard_allows_one_trailing_semicolon():
    with snap.read_only(connection), connection.cursor() as cursor:
        cursor.execute("SELECT 1;")
        assert cursor.fetchone() == (1,)


class UnopenedMySQL:
    """Mimics Django's MySQL connection: opening it sends a SET through the execute wrappers."""

    vendor = "mysql"

    def __init__(self):
        self.wrappers = []
        self.connected = False
        self.sent = []

    @contextlib.contextmanager
    def execute_wrapper(self, wrapper):
        self.wrappers.append(wrapper)
        try:
            yield
        finally:
            self.wrappers.pop()

    def _execute(self, sql):
        def call(sql, params, many, context):
            self.sent.append(sql)

        execute = call
        for wrapper in reversed(self.wrappers):
            execute = functools.partial(wrapper, execute)
        execute(sql, None, False, {})

    def ensure_connection(self):
        if not self.connected:
            self.connected = True
            self._execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")  # init_connection_state

    def cursor(self):
        self.ensure_connection()
        outer = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql):
                outer._execute(sql)
                self.rows = ROWS[sql]

            def fetchall(self):
                return self.rows

        return Cursor()


def test_read_snapshot_opens_a_closed_connection_before_refusing_writes():
    # Opening a connection runs Django's own SET statements; the guard must not see them.
    fake = UnopenedMySQL()

    assert set(snap.read_snapshot(fake)["tables"]) == {"user", "role"}
    assert fake.sent[0].startswith("SET SESSION")
    assert all(sql.startswith("SELECT") for sql in fake.sent[1:])


@pytest.mark.django_db
def test_read_snapshot_refuses_a_database_that_is_not_mysql():
    with pytest.raises(snap.NotMySQL, match="sqlite"):
        snap.read_snapshot(connection)


# --- the vendored snapshot ---


def test_the_vendored_snapshot_was_built_from_the_vendored_sql():
    # Stale when schema/latest.sql changes without a refreshed schema/latest.json.
    vendored = snap.load(snap.SNAPSHOT)

    assert vendored["source"]["sha256"] == snap.vendored_sql_sha256(), (
        "schema/latest.json is stale: schema/latest.sql changed. Refresh it with"
        " manage.py schema_drift --export schema/latest.json against a database loaded from schema/latest.sql"
        " (schema/README.md)."
    )


def test_the_vendored_snapshot_has_the_tables():
    tables = snap.load(snap.SNAPSHOT)["tables"]

    assert len(tables) > 100
    assert {"user", "wallet", "karma_activity_log"} <= set(tables)


def test_the_sql_hash_ignores_line_endings(tmp_path):
    lf, crlf = tmp_path / "lf.sql", tmp_path / "crlf.sql"
    lf.write_bytes(b"CREATE TABLE a (b int);\n")
    crlf.write_bytes(b"CREATE TABLE a (b int);\r\n")

    assert snap.vendored_sql_sha256(lf) == snap.vendored_sql_sha256(crlf)


def test_dump_and_load_round_trip(tmp_path):
    path = tmp_path / "snapshot.json"
    snap.dump(schema(), path)

    assert snap.load(path) == schema()
    assert json.loads(path.read_text(encoding="utf-8")) == schema()
