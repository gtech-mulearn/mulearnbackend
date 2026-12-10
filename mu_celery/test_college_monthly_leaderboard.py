"""Exercise the monthly college query against isolated award and membership tables."""
from datetime import datetime, timezone
from unittest import mock

from django.db import connections, router
from django.db.utils import ConnectionHandler
from django.test.utils import CaptureQueriesContext

from utils.utils import DateTimeUtils
from mu_celery.leaderboard_cron import _build_college_monthly_leaderboard


def test_monthly_colleges_rank_and_count_contributors_across_both_logs(monkeypatch, django_db_blocker):
    alias = "college_board_test"
    settings = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
    monkeypatch.setitem(connections.databases, alias, settings.settings["default"])
    db = connections[alias]
    try:
        with django_db_blocker.unblock(), db.cursor() as cursor:
            cursor.executescript("""
                CREATE TABLE organization (id TEXT PRIMARY KEY, title TEXT, code TEXT, org_type TEXT);
                CREATE TABLE user_organization_link (org_id TEXT, user_id TEXT);
                CREATE TABLE karma_activity_log (user_id TEXT, karma INT, created_at TEXT, appraiser_approved INT);
                CREATE TABLE intern_karma_activity_log (user_id TEXT, karma INT, created_at TEXT);
                INSERT INTO organization VALUES
                    ('mixed','Mixed','M','College'), ('intern','Intern','I','College'),
                    ('ordinary','Ordinary','O','College'), ('inactive','Inactive','X','College');
                INSERT INTO user_organization_link VALUES
                    ('mixed','both'), ('mixed','intern-a'), ('mixed','intern-a'),
                    ('intern','intern-b'), ('ordinary','student'), ('inactive','other');
                INSERT INTO karma_activity_log VALUES
                    ('both',10,'2026-06-01 00:00:00',1), ('student',20,'2026-06-15',1),
                    ('other',100,'2026-06-15',0), ('other',100,'2026-07-01 00:00:00',1);
                INSERT INTO intern_karma_activity_log VALUES
                    ('both',4,'2026-06-15'), ('intern-a',9,'2026-06-15'),
                    ('intern-b',30,'2026-06-15'), ('other',100,'2026-05-31');
            """)
        month = (datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 7, 1, tzinfo=timezone.utc))
        with mock.patch.object(router, "db_for_read", return_value=alias), \
                mock.patch.object(DateTimeUtils, "get_current_month_range", return_value=month), \
                django_db_blocker.unblock(), CaptureQueriesContext(db) as queries:
            rows = _build_college_monthly_leaderboard()

        assert len(queries) == 1
        assert [(r["id"], r["total_karma"], r["students"]) for r in rows] == [
            ("intern", 30, 1), ("mixed", 23, 2), ("ordinary", 20, 1),
        ]
    finally:
        db.close()
        del connections[alias]
