"""End-to-end leaderboard reads on an isolated database with more than two pages."""
import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from django.db import connections, router
from django.db.utils import ConnectionHandler
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from api.dashboard.profile.profile_serializer import get_karma_rank
from api.leaderboard import leaderboard_view as views
from db.user import User
from utils.utils import DateTimeUtils


@pytest.fixture
def board_db(monkeypatch, django_db_blocker):
    alias = "ranked_board_test"
    config = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
    monkeypatch.setitem(connections.databases, alias, config.settings["default"])
    db = connections[alias]
    month = (datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 7, 1, tzinfo=timezone.utc))
    try:
        with django_db_blocker.unblock(), patch.object(router, "db_for_read", return_value=alias), \
                patch.object(DateTimeUtils, "get_current_month_range", return_value=month), \
                patch.object(views, "get_or_rebuild_leaderboard", side_effect=lambda key, build, **kw: build()):
            with db.cursor() as c:
                c.executescript("""
                    CREATE TABLE user (id TEXT PRIMARY KEY, muid TEXT, full_name TEXT, exist_in_guild INT,
                                       suspended_at TEXT, suspended_by TEXT);
                    CREATE TABLE role (id TEXT PRIMARY KEY, title TEXT);
                    CREATE TABLE user_role_link (user_id TEXT, role_id TEXT, verified INT);
                    CREATE TABLE user_organization_link (id INTEGER PRIMARY KEY, user_id TEXT, org_id TEXT);
                    CREATE TABLE organization (id TEXT PRIMARY KEY, title TEXT, code TEXT, org_type TEXT,
                                               cached_total_karma INT, cached_member_count INT);
                    CREATE TABLE wallet (id TEXT PRIMARY KEY, user_id TEXT, karma INT, updated_at DATETIME, created_at DATETIME);
                    CREATE TABLE karma_activity_log (user_id TEXT, karma INT, created_at TEXT, appraiser_approved INT);
                    CREATE TABLE intern_karma_activity_log (user_id TEXT, karma INT, created_at TEXT);
                    INSERT INTO role VALUES ('s','Student'),('m','Mentor');
                """)
                for n in range(1, 46):
                    key = f"{n:02}"
                    # Exact score and timestamp tie across the first page boundary.
                    score = 100 - (20 if n == 21 else n)
                    c.execute("INSERT INTO user VALUES (%s,%s,%s,1,NULL,NULL)", [key, f"mu-{key}", f"Learner {key}"])
                    c.execute("INSERT INTO organization VALUES (%s,%s,%s,'College',%s,1)",
                              [key, f"Campus {key}", f"C-{key}", score])
                    c.execute("INSERT INTO user_organization_link (user_id,org_id) VALUES (%s,%s)", [key, key])
                    c.execute("INSERT INTO user_role_link VALUES (%s,'s',1)", [key])
                    c.execute("INSERT INTO wallet VALUES (%s,%s,%s,'2026-06-15','2026-06-01')", [key, key, score])
                    c.execute("INSERT INTO intern_karma_activity_log VALUES (%s,%s,'2026-06-15')", [key, score])
                c.executescript("""
                    INSERT INTO user_role_link VALUES ('37','m',1), ('37','s',1);
                    INSERT INTO user_organization_link (user_id,org_id) VALUES ('37','37');
                    INSERT INTO user VALUES ('other','other','Community member',1,NULL,NULL);
                    INSERT INTO wallet VALUES ('other','other',999,'2026-06-15','2026-06-01');
                """)
            yield db
    finally:
        db.close()
        del connections[alias]


@pytest.mark.parametrize("view,identity,prefix,partial", [
    (views.StudentsLeaderboard, "muid", "mu-", "ARNER 37"),
    (views.StudentsMonthlyLeaderboard, "muid", "mu-", "ARNER 37"),
    (views.CollegeLeaderboard, "code", "C-", "MPUS 37"),
    (views.CollegeMonthlyLeaderboard, "code", "C-", "MPUS 37"),
])
def test_ranked_endpoints(board_db, view, identity, prefix, partial):
    def get(**params):
        return view.as_view()(APIRequestFactory().get("/", params)).data["response"]

    legacy = get()
    assert len(legacy) == 20 and "rank" not in legacy[0]
    with CaptureQueriesContext(board_db) as queries:
        page = get(pageIndex=2, perPage=20)
    assert len(queries) <= 3
    assert page["pagination"] == dict(count=45, totalPages=3, isNext=True, isPrev=True, nextPage=3)
    assert [(r[identity], r["rank"]) for r in page["data"]] == [
        (prefix + f"{n:02}", n) for n in range(21, 41)
    ]
    for term in (partial, prefix.swapcase() + "37"):
        result = get(search=term)
        assert result["data"] == [page["data"][16]]
        assert result["pagination"]["count"] == 1
    assert get(search="no such member")["data"] == []
    assert get(perPage=20)["data"][-1]["rank"] == 20


@pytest.mark.parametrize("view", [views.StudentsMonthlyLeaderboard, views.CollegeMonthlyLeaderboard])
def test_monthly_pages_reuse_one_snapshot(board_db, view):
    cached = {}

    def fake_cache(key, build, **kw):
        if key not in cached:
            cached[key] = json.loads(json.dumps(build()))
        return json.loads(json.dumps(cached[key]))

    def get(**params):
        return view.as_view()(APIRequestFactory().get("/", params)).data["response"]

    with patch.object(views, "get_or_rebuild_leaderboard", side_effect=fake_cache):
        first = get(pageIndex=1, perPage=20)
        with CaptureQueriesContext(board_db) as queries:
            later = get(pageIndex=3, perPage=20)
            found = get(search="37")
    assert len(cached) == 1 and next(iter(cached)).endswith(":ranked")
    # Reading the snapshot runs no board query; only the page's display lookup may run.
    assert len(queries) <= (2 if view is views.StudentsMonthlyLeaderboard else 0)
    assert [r["rank"] for r in first["data"]] == list(range(1, 21))
    assert [r["rank"] for r in later["data"]] == list(range(41, 46))
    assert [r["rank"] for r in found["data"]] == [37]


def test_monthly_students_without_karma_are_left_off(board_db):
    with board_db.cursor() as c:
        c.execute("INSERT INTO user VALUES ('idle','mu-idle','Idle learner',1,NULL,NULL)")
        c.execute("INSERT INTO user_role_link VALUES ('idle','s',1)")
        c.execute("INSERT INTO user_organization_link (user_id,org_id) VALUES ('idle','01')")

    def get(view, **params):
        return view.as_view()(APIRequestFactory().get("/", params)).data["response"]

    assert get(views.StudentsMonthlyLeaderboard, perPage=50)["pagination"]["count"] == 45
    assert get(views.StudentsMonthlyLeaderboard, search="idle")["data"] == []
    assert get(views.StudentsLeaderboard, search="idle")["data"][0]["rank"] == 46


def test_profile_and_student_board_agree(board_db):
    user = User.objects.only("id", "exist_in_guild", "wallet_user__karma", "wallet_user__updated_at",
                             "wallet_user__created_at").select_related("wallet_user").get(id="37")
    assert get_karma_rank(user, ["Student", "Mentor"]) == 37
    other = User.objects.only("id", "exist_in_guild", "wallet_user__karma", "wallet_user__updated_at",
                              "wallet_user__created_at").select_related("wallet_user").get(id="other")
    assert get_karma_rank(other, []) == 1
