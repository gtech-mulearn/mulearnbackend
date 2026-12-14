import pytest
from rest_framework.test import APIClient
from db.projects import Project

# These tests write schema tables, so they run on the MySQL tier (tests/README.md).
pytestmark = [pytest.mark.mysql, pytest.mark.django_db]


@pytest.fixture
def draft_project(user_fixture):
    return Project.objects.create(id="p-draft", title="Draft", description="d",
                                  status="draft", created_by=user_fixture, updated_by=user_fixture)


@pytest.fixture
def other_project(other_user_fixture):
    return Project.objects.create(id="p-other", title="Other", description="o",
                                  status="published", created_by=other_user_fixture, updated_by=other_user_fixture)


@pytest.mark.django_db
def test_list_by_muid_owner_sees_all_statuses(auth_client, user_fixture, project_fixture, draft_project):
    resp = auth_client.get(f"/api/v1/dashboard/projects/?muid={user_fixture.muid}")
    ids = [p["id"] for p in resp.json()["response"]["data"]["Projects"]]
    assert project_fixture.id in ids
    assert draft_project.id in ids


@pytest.mark.django_db
def test_list_by_muid_public_viewer_only_sees_published(other_auth_client, user_fixture, project_fixture, draft_project):
    resp = other_auth_client.get(f"/api/v1/dashboard/projects/?muid={user_fixture.muid}")
    ids = [p["id"] for p in resp.json()["response"]["data"]["Projects"]]
    assert project_fixture.id in ids
    assert draft_project.id not in ids


@pytest.mark.django_db
def test_list_by_muid_includes_member_of_projects(other_auth_client, user_fixture, other_user_fixture, project_fixture):
    # Created directly: the members route only matches UUID project ids.
    from db.projects import ProjectMember
    ProjectMember.objects.create(project=project_fixture, user=other_user_fixture, created_by=user_fixture)
    resp = other_auth_client.get(f"/api/v1/dashboard/projects/?muid={other_user_fixture.muid}")
    ids = [p["id"] for p in resp.json()["response"]["data"]["Projects"]]
    assert project_fixture.id in ids


@pytest.mark.django_db
def test_status_filter_explicit(auth_client, user_fixture, project_fixture, draft_project):
    resp = auth_client.get(f"/api/v1/dashboard/projects/?muid={user_fixture.muid}&status=draft")
    ids = [p["id"] for p in resp.json()["response"]["data"]["Projects"]]
    assert draft_project.id in ids
    assert project_fixture.id not in ids


# --- sortBy=upvotes (issue #3532) -------------------------------------------

from datetime import datetime, timedelta, timezone as dt_timezone

from db.projects import ProjectMember, Vote
from db.user import User

LIST_URL = "/api/v1/dashboard/projects/"
BASE_TIME = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)


def _make_project(pid, owner, days_ago, status="published"):
    project = Project.objects.create(id=pid, title=pid, description="d", status=status,
                                     created_by=owner, updated_by=owner)
    # created_at is auto_now_add, so pin it afterwards to control tie order.
    Project.objects.filter(id=pid).update(created_at=BASE_TIME - timedelta(days=days_ago))
    return project


def _voters(n, prefix="voter"):
    return [User.objects.create(id=f"u-{prefix}-{i}", muid=f"MU-{prefix.upper()}-{i}",
                                full_name=f"{prefix} {i}", email=f"{prefix}{i}@test.com")
            for i in range(n)]


def _vote(project, users, value="upvote"):
    for u in users:
        Vote.objects.create(project=project, user=u, vote=value, created_by=u, updated_by=u)


def _ids(resp):
    assert resp.status_code == 200, resp.content
    return [p["id"] for p in resp.json()["response"]["data"]["Projects"]]


@pytest.fixture
def ranked_projects(user_fixture):
    """p-top: 3 upvotes, p-mid: 1 upvote, p-none: 0 votes.

    Creation order (newest first: p-top, p-none, p-mid) differs from both vote
    orders, so a sort that silently falls back to -created_at is caught."""
    voters = _voters(3)
    top = _make_project("p-top", user_fixture, days_ago=1)
    mid = _make_project("p-mid", user_fixture, days_ago=10)
    none = _make_project("p-none", user_fixture, days_ago=5)
    _vote(top, voters)
    _vote(mid, voters[:1])
    return top, mid, none


@pytest.mark.django_db
def test_sort_by_upvotes_descending(auth_client, ranked_projects):
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy=-upvotes")) == ["p-top", "p-mid", "p-none"]


@pytest.mark.django_db
def test_sort_by_upvotes_ascending(auth_client, ranked_projects):
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy=upvotes")) == ["p-none", "p-mid", "p-top"]


@pytest.mark.django_db
def test_sort_by_upvotes_ignores_downvotes(auth_client, user_fixture):
    voters = _voters(4)
    hated = _make_project("p-hated", user_fixture, days_ago=1)   # newer, 4 downvotes
    liked = _make_project("p-liked", user_fixture, days_ago=9)   # older, 1 upvote
    _vote(hated, voters, value="downvote")
    _vote(liked, voters[:1])
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy=-upvotes")) == ["p-liked", "p-hated"]


@pytest.mark.django_db
@pytest.mark.parametrize("sort_by", ["-upvotes", "upvotes"])
def test_sort_by_upvotes_ties_broken_by_newest_first(auth_client, user_fixture, sort_by):
    voters = _voters(3)
    old = _make_project("p-old", user_fixture, days_ago=30)
    new = _make_project("p-new", user_fixture, days_ago=2)
    mid = _make_project("p-midage", user_fixture, days_ago=15)
    star = _make_project("p-star", user_fixture, days_ago=35)  # most votes, older than the tie
    low = _make_project("p-low", user_fixture, days_ago=40)    # no votes, oldest
    for p in (old, new, mid):
        _vote(p, voters[:2])
    _vote(star, voters)
    tied = ["p-new", "p-midage", "p-old"]  # newest first in either direction
    expected = ["p-star", *tied, "p-low"] if sort_by == "-upvotes" else ["p-low", *tied, "p-star"]
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy={sort_by}")) == expected


@pytest.mark.django_db
def test_sort_by_upvotes_with_muid_not_inflated_by_members(auth_client, user_fixture):
    """The ?muid= filter joins project members; that join must not multiply vote counts."""
    voters = _voters(2)
    crowded = _make_project("p-crowded", user_fixture, days_ago=1)  # 3 members, 1 upvote
    popular = _make_project("p-popular", user_fixture, days_ago=9)  # 0 members, 2 upvotes
    for name in ("Ann", "Bob", "Cal"):
        ProjectMember.objects.create(project=crowded, external_name=name, created_by=user_fixture)
    _vote(crowded, voters[:1])
    _vote(popular, voters)
    resp = auth_client.get(f"{LIST_URL}?muid={user_fixture.muid}&sortBy=-upvotes")
    assert _ids(resp) == ["p-popular", "p-crowded"]


@pytest.mark.django_db
def test_sort_by_upvotes_pages_are_stable(auth_client, user_fixture):
    voters = _voters(2)
    # Two projects per vote count so page boundaries sit on ties; the newest
    # projects have the fewest votes so the order differs from -created_at.
    for i, n in enumerate([0, 0, 1, 1, 2, 2]):
        _vote(_make_project(f"p-pg-{i}", user_fixture, days_ago=i), voters[:n])
    expected = ["p-pg-4", "p-pg-5", "p-pg-2", "p-pg-3", "p-pg-0", "p-pg-1"]
    seen = []
    for page in range(1, 7):
        resp = auth_client.get(f"{LIST_URL}?sortBy=-upvotes&perPage=1&pageIndex={page}")
        seen += _ids(resp)
    assert seen == expected


@pytest.mark.django_db
def test_sort_by_upvotes_combines_with_search(auth_client, user_fixture):
    voters = _voters(2)
    a = _make_project("p-robot-a", user_fixture, days_ago=1)
    b = _make_project("p-robot-b", user_fixture, days_ago=2)
    c = _make_project("p-garden", user_fixture, days_ago=3)
    _vote(a, voters[:1])
    _vote(b, voters)
    _vote(c, voters)
    assert _ids(auth_client.get(f"{LIST_URL}?search=robot&sortBy=-upvotes")) == ["p-robot-b", "p-robot-a"]


@pytest.mark.django_db
def test_sort_by_created_at_unchanged(auth_client, ranked_projects):
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy=-created_at")) == ["p-top", "p-none", "p-mid"]
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy=created_at")) == ["p-mid", "p-none", "p-top"]


@pytest.mark.django_db
def test_unknown_sort_is_ignored(auth_client, ranked_projects):
    # Falls back to the model's default ordering (-created_at).
    assert _ids(auth_client.get(f"{LIST_URL}?sortBy=foo")) == ["p-top", "p-none", "p-mid"]


@pytest.mark.django_db
def test_no_sort_keeps_newest_first(auth_client, ranked_projects):
    # The upvote annotation makes this a GROUP BY query, where Django drops
    # Meta.ordering; the default newest-first order must survive that.
    assert _ids(auth_client.get(LIST_URL)) == ["p-top", "p-none", "p-mid"]


@pytest.mark.django_db
@pytest.mark.parametrize("query", ["", "?sortBy=-created_at", "?sortBy=created_at", "?sortBy=foo"])
def test_votes_counted_only_when_sorting_by_upvotes(auth_client, ranked_projects, query):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as ctx:
        _ids(auth_client.get(f"{LIST_URL}{query}"))
    assert not [q["sql"] for q in ctx.captured_queries if "GROUP BY" in q["sql"]]


@pytest.mark.django_db
def test_votes_counted_when_sorting_by_upvotes(auth_client, ranked_projects):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as ctx:
        _ids(auth_client.get(f"{LIST_URL}?sortBy=-upvotes"))
    assert any("GROUP BY" in q["sql"] for q in ctx.captured_queries)
