"""manage.py schema_drift against the MySQL tier's database, loaded from schema/latest.sql (issue 0055)."""

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from building_blocks.persistence import schema_snapshot as snap

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


def test_the_vendored_snapshot_matches_the_loaded_schema():
    # Stale when schema/latest.json no longer describes what schema/latest.sql builds.
    differences = snap.compare(snap.load(snap.SNAPSHOT), snap.read_snapshot(connection))

    assert not differences, "schema/latest.json is stale:\n" + "\n".join(d.describe() for d in differences)


def test_the_command_reports_no_differences(capsys):
    call_command("schema_drift")

    assert "No differences" in capsys.readouterr().out


def test_an_extra_index_added_locally_is_reported(capsys):
    with connection.cursor() as cursor:
        cursor.execute("CREATE INDEX idx_drift_probe ON role (title)")
    try:
        with pytest.raises(SystemExit) as exit_:
            call_command("schema_drift")
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP INDEX idx_drift_probe ON role")

    assert exit_.value.code == 1
    assert "role: extra index idx_drift_probe: BTREE (title)" in capsys.readouterr().out


def test_the_command_issues_no_write_statement():
    with CaptureQueriesContext(connection) as queries:
        call_command("schema_drift")

    statements = [query["sql"] for query in queries.captured_queries]
    assert statements
    assert [sql for sql in statements if not sql.lstrip().upper().startswith("SELECT")] == []
