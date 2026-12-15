"""schema/REQUIRED, missing_schema_ids(), schema_check and config_check --schema (issue 0052).

The fake schema_migration table is created inside each test's transaction on the SQLite tier, so
the rollback removes it.
"""

import logging
import re
from pathlib import Path

import pytest
from django.core import checks
from django.core.management import call_command, load_command_class
from django.db import OperationalError, connection

from building_blocks.health import schema
from building_blocks.tests.test_config_check import env_file

ROOT = Path(__file__).resolve().parents[2]
APPLIED = "alter-1.98"
MISSING = "alter-2.00"


def a_required_file(tmp_path, text):
    path = tmp_path / "REQUIRED"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def required(tmp_path, monkeypatch):
    """schema/REQUIRED names APPLIED and MISSING."""
    path = a_required_file(tmp_path, f"# needed\n{APPLIED}\n\n{MISSING}  # the ledger\n")
    monkeypatch.setattr(schema, "required_file", lambda: path)
    return path


@pytest.fixture
def migration_table(db):
    """A schema_migration table that records APPLIED."""
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE schema_migration (id varchar(255) PRIMARY KEY)")
        cursor.execute("INSERT INTO schema_migration (id) VALUES (%s), (%s)", [APPLIED, "alter-1.95"])


# schema/REQUIRED


def test_required_ids_skip_blank_lines_and_comments(tmp_path):
    path = a_required_file(tmp_path, f"# header\n\n{APPLIED}\n  {MISSING}   # why\nalter-1.95\n")

    assert schema.required_ids(path) == [APPLIED, MISSING, "alter-1.95"]


@pytest.mark.parametrize(
    "line", ["20261215-0352-karma-ledger-entry", "alter-2.00.sql", "2.00", "alter-2", "Alter-2.00", "x"]
)
def test_a_line_that_isnt_an_alter_id_is_refused(tmp_path, line):
    with pytest.raises(ValueError, match=f"line 2: '{re.escape(line)}' isn't an alter id"):
        schema.required_ids(a_required_file(tmp_path, f"{APPLIED}\n{line}\n"))


def test_an_id_listed_twice_is_refused(tmp_path):
    with pytest.raises(ValueError, match=f"line 3: {APPLIED} is listed twice"):
        schema.required_ids(a_required_file(tmp_path, f"{APPLIED}\n{MISSING}\n{APPLIED}\n"))


def number(version):
    """alter-2.00 or 2.00 as (2, 0): numbers, so the legacy alter-1.9 sorts before alter-1.10."""
    major, minor = version.removeprefix("alter-").split(".")
    return int(major), int(minor)


def test_the_repositorys_required_file_names_only_vendored_alters():
    """Every required alter is in the vendored schema, so the MySQL tier tests with it."""
    ids = schema.required_ids(ROOT / "schema" / "REQUIRED")
    vendored = re.search(r"schema version (\d+\.\d+)\)", (ROOT / "schema" / "SOURCE").read_text(encoding="utf-8"))

    assert ids
    assert vendored
    newer = [alter_id for alter_id in ids if number(alter_id) > number(vendored.group(1))]
    assert newer == [], f"schema/REQUIRED names alters newer than the vendored schema: {newer}"


# missing_schema_ids()


def test_missing_ids_are_the_required_ids_schema_migration_lacks(required, migration_table):
    assert schema.missing_schema_ids() == [MISSING]


def test_without_schema_migration_nothing_is_missing_and_a_warning_is_logged(required, db, caplog):
    with caplog.at_level(logging.WARNING, logger="building_blocks.health.schema"):
        assert schema.missing_schema_ids() == []

    assert "schema_migration doesn't exist yet" in caplog.text


def test_an_empty_required_list_needs_no_query(tmp_path, monkeypatch, django_assert_num_queries, db):
    monkeypatch.setattr(schema, "required_file", lambda: a_required_file(tmp_path, "# nothing yet\n"))

    with django_assert_num_queries(0):
        assert schema.missing_schema_ids() == []


# check()


def test_warn_passes_and_names_the_missing_ids(required, migration_table):
    result = schema.check(schema.WARN)

    assert result.passed
    assert result.missing == (MISSING,)
    assert MISSING in result.message() and "SCHEMA_CHECK=warn" in result.message()


def test_enforce_fails_and_names_the_missing_ids(required, migration_table):
    result = schema.check(schema.ENFORCE)

    assert not result.passed
    assert MISSING in result.message() and "SCHEMA_CHECK=enforce" in result.message()


def test_every_required_id_applied_passes_enforce(tmp_path, monkeypatch, migration_table):
    monkeypatch.setattr(schema, "required_file", lambda: a_required_file(tmp_path, f"{APPLIED}\nalter-1.95\n"))

    result = schema.check(schema.ENFORCE)

    assert result.passed and result.missing == () and result.unknown is None


def test_without_schema_migration_warn_passes_and_enforce_fails(required, db):
    warned = schema.check(schema.WARN)
    enforced = schema.check(schema.ENFORCE)

    assert warned.passed
    assert not enforced.passed
    assert "no schema_migration table" in enforced.message()


@pytest.fixture
def unreadable_database(monkeypatch):
    def refuse(required, using):
        raise OperationalError('(2003, "Can\'t connect to MySQL server")')

    monkeypatch.setattr(schema, "_applied", refuse)


def test_an_unreadable_database_passes_warn_and_fails_enforce(required, unreadable_database):
    warned = schema.check(schema.WARN)
    enforced = schema.check(schema.ENFORCE)

    assert warned.passed and "couldn't be read" in warned.message()
    assert not enforced.passed and "couldn't be read" in enforced.message()


def test_a_broken_required_file_passes_warn_and_raises_with_enforce(tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "required_file", lambda: a_required_file(tmp_path, "not-an-id\n"))

    assert schema.check(schema.WARN).passed
    with pytest.raises(ValueError, match="isn't an alter id"):
        schema.check(schema.ENFORCE)


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError, match="SCHEMA_CHECK must be one of warn, enforce"):
        schema.check("strict")


# manage.py schema_check


def test_schema_check_with_enforce_exits_1_naming_the_missing_id(required, migration_table, settings, capsys):
    settings.SCHEMA_CHECK = schema.ENFORCE

    with pytest.raises(SystemExit) as exit:
        call_command("schema_check")

    assert exit.value.code == 1
    assert MISSING in capsys.readouterr().err


def test_schema_check_with_warn_starts_and_logs(required, migration_table, settings, capsys, caplog):
    settings.SCHEMA_CHECK = schema.WARN

    with caplog.at_level(logging.WARNING, logger="building_blocks.health.schema"):
        call_command("schema_check")

    assert MISSING in capsys.readouterr().err
    assert MISSING in caplog.text


def test_schema_check_with_warn_survives_any_failure(required, settings, monkeypatch, caplog):
    settings.SCHEMA_CHECK = schema.WARN

    def broken(mode):
        raise RuntimeError("something unexpected")

    monkeypatch.setattr(schema, "check", broken)

    with caplog.at_level(logging.ERROR, logger="building_blocks.health.schema"):
        call_command("schema_check")

    assert "the server starts anyway" in caplog.text


def test_schema_check_with_warn_starts_even_when_a_system_check_fails(
    required, migration_table, settings, monkeypatch, capsys
):
    # As manage.py runs it: from the command line the system checks aren't skipped.
    settings.SCHEMA_CHECK = schema.WARN
    monkeypatch.setattr(checks, "run_checks", lambda *args, **kwargs: [checks.Error("broken", id="probe.E001")])

    load_command_class("building_blocks", "schema_check").execute(force_color=False, no_color=False, skip_checks=False)

    assert MISSING in capsys.readouterr().err


def test_schema_check_with_enforce_lets_an_unexpected_failure_stop_the_start(required, settings, monkeypatch):
    settings.SCHEMA_CHECK = schema.ENFORCE

    def broken(mode):
        raise RuntimeError("something unexpected")

    monkeypatch.setattr(schema, "check", broken)

    with pytest.raises(RuntimeError):
        call_command("schema_check")


def test_schema_check_reports_when_every_alter_is_applied(tmp_path, monkeypatch, migration_table, settings, capsys):
    monkeypatch.setattr(schema, "required_file", lambda: a_required_file(tmp_path, f"{APPLIED}\n"))
    settings.SCHEMA_CHECK = schema.ENFORCE

    call_command("schema_check")

    assert "has applied every alter" in capsys.readouterr().out


# manage.py config_check --schema


def test_config_check_reports_missing_ids_as_a_problem_with_enforce(tmp_path, required, migration_table, capsys):
    path = env_file(tmp_path, SCHEMA_CHECK="enforce")

    with pytest.raises(SystemExit) as exit:
        call_command("config_check", "--env-file", str(path), "--schema")

    assert exit.value.code == 1
    assert MISSING in capsys.readouterr().err


def test_config_check_warns_about_missing_ids_with_warn(tmp_path, required, migration_table, capsys):
    call_command("config_check", "--env-file", str(env_file(tmp_path, SCHEMA_CHECK="warn")), "--schema")

    output = capsys.readouterr()
    assert "every declared setting is valid" in output.out
    assert f"Warning: The database hasn't applied 1 alter(s) in schema/REQUIRED: {MISSING}" in output.err


def test_config_check_without_schema_doesnt_query_the_database(
    tmp_path, required, capsys, django_assert_num_queries, db
):
    with django_assert_num_queries(0):
        call_command("config_check", "--env-file", str(env_file(tmp_path, SCHEMA_CHECK="enforce")))

    assert "every declared setting is valid" in capsys.readouterr().out
