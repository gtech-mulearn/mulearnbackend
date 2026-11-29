"""manage.py schema_drift on the unit tier (issue 0055). The information_schema read is stubbed."""

import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from building_blocks.persistence import schema_snapshot as snap
from building_blocks.tests.test_schema_snapshot import schema

EXTRA_INDEX = {"unique": False, "type": "BTREE", "columns": ["email"]}


@pytest.fixture
def snapshot_file(tmp_path):
    path = tmp_path / "latest.json"
    snap.dump({"source": {"file": "schema/latest.sql", "sha256": "abc"}, **schema()}, path)
    return path


@pytest.fixture
def database(monkeypatch):
    """Stubs the information_schema read; set .value to what the database 'has'."""

    class Stub:
        value = schema()
        calls = 0

    def read(connection):
        Stub.calls += 1
        return Stub.value

    monkeypatch.setattr(snap, "read_snapshot", read)
    return Stub


def test_no_differences_exits_zero(snapshot_file, database, capsys):
    call_command("schema_drift", "--snapshot", str(snapshot_file))

    out = capsys.readouterr().out
    assert "No differences" in out
    assert "2 tables" in out
    assert database.calls == 1


def test_an_extra_index_is_reported_and_exits_one(snapshot_file, database, capsys):
    database.value = schema(user__indexes__idx_user_email=EXTRA_INDEX)

    with pytest.raises(SystemExit) as exit_:
        call_command("schema_drift", "--snapshot", str(snapshot_file))

    out = capsys.readouterr().out
    assert exit_.value.code == 1
    assert "user: extra index idx_user_email: BTREE (email)" in out
    assert "1 difference(s)" in out


def test_json_format(snapshot_file, database, capsys):
    database.value = schema(user__indexes__idx_user_email=EXTRA_INDEX)

    with pytest.raises(SystemExit):
        call_command("schema_drift", "--snapshot", str(snapshot_file), "--format", "json")

    report = json.loads(capsys.readouterr().out)
    assert report["count"] == 1
    assert report["differences"] == [
        {"table": "user", "kind": "extra_index", "name": "idx_user_email", "detail": "BTREE (email)"}
    ]
    assert report["snapshot"] == str(snapshot_file)


def test_json_format_with_no_differences(snapshot_file, database, capsys):
    call_command("schema_drift", "--snapshot", str(snapshot_file), "--format", "json")

    report = json.loads(capsys.readouterr().out)
    assert report["count"] == 0
    assert report["differences"] == []


def test_export_writes_the_snapshot_with_its_source(tmp_path, database, capsys):
    path = tmp_path / "out" / "latest.json"

    call_command("schema_drift", "--export", str(path))

    written = snap.load(path)
    assert written["tables"] == schema()["tables"]
    assert written["source"] == {"file": "schema/latest.sql", "sha256": snap.vendored_sql_sha256()}


def test_a_missing_snapshot_is_an_error(tmp_path, database):
    with pytest.raises(CommandError, match="No snapshot"):
        call_command("schema_drift", "--snapshot", str(tmp_path / "absent.json"))


@pytest.mark.django_db
def test_a_database_that_is_not_mysql_is_an_error(snapshot_file):
    with pytest.raises(CommandError, match="MySQL"):
        call_command("schema_drift", "--snapshot", str(snapshot_file))
