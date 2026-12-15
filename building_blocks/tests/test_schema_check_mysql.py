"""The schema check against the vendored schema on MySQL (issue 0052).

The vendored schema has no schema_migration table: the db-scripts runner (issue 0050) creates it
the first time it runs on a database, so this checks a database it hasn't run on yet. It only
reads: creating a table here would commit (DDL ends MySQL's transaction) and leak into the test
database.
"""

import logging

import pytest

from building_blocks.health import schema

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


def test_today_nothing_is_missing_and_a_warning_says_why(caplog):
    with caplog.at_level(logging.WARNING, logger="building_blocks.health.schema"):
        assert schema.missing_schema_ids() == []

    assert "schema_migration doesn't exist yet" in caplog.text


def test_today_warn_starts_and_enforce_refuses():
    assert schema.check(schema.WARN).passed
    enforced = schema.check(schema.ENFORCE)
    assert not enforced.passed
    assert "no schema_migration table" in enforced.message()
