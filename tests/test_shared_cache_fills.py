"""The request filling a shared cache gets a minute for the build, past its deadline (issue 0033).

Stopped at 9 s every time, a slow build would never be stored, and every later request would build
and be stopped too. Each shared cache builds inside request_deadline.filling(name) on a miss: one
request at a time claims the fill and gets FILL_SECONDS for the build; the others, and every request
while the cache is down, are stopped at their deadline. A hit claims nothing. Each test runs inside
a request with 5 s left and records, when the build starts, how long it had left and which fills
were claimed.
"""

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest

from building_blocks import request_deadline

CLAIM = "deadline-fill:"


class FakeClaims:
    """The default cache, as request_deadline.filling() claims in it: add(), get() and delete(), or down."""

    def __init__(self):
        self.keys = {}
        self.down = False

    def add(self, key, value, timeout=None):
        if self.down:
            raise ConnectionError("cache Redis down")
        if key in self.keys:
            return False
        self.keys[key] = value
        return True

    def get(self, key):
        if self.down:
            raise ConnectionError("cache Redis down")
        return self.keys.get(key)

    def delete(self, key):
        if self.down:
            raise ConnectionError("cache Redis down")
        self.keys.pop(key, None)


@pytest.fixture(autouse=True)
def fills(monkeypatch):
    fake = FakeClaims()
    monkeypatch.setattr(request_deadline, "_claims", lambda: fake)
    Built.fills = fake
    return fake


class Built(Exception):
    """Raised where the build starts: the seconds the request had left, and what was claimed."""

    fills: FakeClaims

    def __init__(self):
        super().__init__()
        self.left = request_deadline.time_to_stop()
        self.claims = sorted(key.removeprefix(CLAIM) for key in self.fills.keys)

    @property
    def given_the_fills_time(self) -> bool:
        return self.left is not None and self.left > 5

    @property
    def held_to_its_deadline(self) -> bool:
        return self.left is not None and 0 < self.left <= 5


def build(*args, **kwargs):
    raise Built()


def not_built(*args, **kwargs):
    raise AssertionError("a hit must not build")


@contextmanager
def in_a_read():
    token = request_deadline._budget.set(
        request_deadline._Budget(ends_at=request_deadline.time.monotonic() + 5, stoppable=True)
    )
    try:
        yield
    finally:
        request_deadline._budget.reset(token)


def at_the_build(call) -> Built:
    with in_a_read():
        with pytest.raises(Built) as raised:
            call()
    assert Built.fills.keys == {}, "the claim is let go after the build"
    return raised.value


def claimed(call, name) -> bool:
    """Whether the build claimed ``name`` and had the fill's time, not the request's 5 s."""
    built = at_the_build(call)
    return built.given_the_fills_time and built.claims == [name]


def a_hit(call):
    with in_a_read():
        result = call()
        assert request_deadline.time_to_stop() is not None
    assert Built.fills.keys == {}
    return result


class Cache:
    def __init__(self, value=None):
        self.value = value

    def get(self, key, default=None):
        return self.value if self.value is not None else default

    def get_many(self, keys):
        return {} if self.value is None else {key: self.value for key in keys}

    def set(self, *args, **kwargs):
        pass

    def add(self, *args, **kwargs):
        return True

    def delete(self, *args, **kwargs):
        pass


def test_the_ig_lists(monkeypatch):
    from utils import ig_members

    monkeypatch.setattr(ig_members, "ig_list_cache_key", lambda base_key: f"{base_key}:v2")
    monkeypatch.setattr(ig_members, "cache", Cache())
    assert claimed(lambda: ig_members.cached_ig_list("igs", build, 60), "igs")

    monkeypatch.setattr(ig_members, "cache", Cache(value=["cached"]))
    assert a_hit(lambda: ig_members.cached_ig_list("igs", not_built, 60)) == ["cached"]


def test_cache_view_response(monkeypatch):
    import django.core.cache

    from utils.utils import cache_view_response

    monkeypatch.setattr(django.core.cache, "cache", Cache())

    @cache_view_response("shared", 60)
    def view(self, request):
        raise Built()

    assert claimed(lambda: view(None, None), "shared")

    monkeypatch.setattr(django.core.cache, "cache", Cache(value={"ok": True}))

    @cache_view_response("shared", 60)
    def cached_view(self, request):
        return not_built()

    assert a_hit(lambda: cached_view(None, None)).data == {"ok": True}


def test_the_leaderboard(monkeypatch):
    from api.leaderboard import leaderboard_view

    monkeypatch.setattr(leaderboard_view, "safe_cache_get", lambda key: None)
    monkeypatch.setattr(leaderboard_view, "state", Cache())
    assert claimed(lambda: leaderboard_view.get_or_rebuild_leaderboard("board", build), "board")

    monkeypatch.setattr(leaderboard_view, "safe_cache_get", lambda key: '["cached"]')
    assert a_hit(lambda: leaderboard_view.get_or_rebuild_leaderboard("board", not_built)) == ["cached"]


def test_the_leaderboards_waiters_fallback_can_be_stopped(monkeypatch):
    """A request that waited for another's build and then builds without caching is a plain read."""
    from api.leaderboard import leaderboard_view

    taken = Cache()
    taken.add = lambda *args, **kwargs: False
    monkeypatch.setattr(leaderboard_view, "safe_cache_get", lambda key: None)
    monkeypatch.setattr(leaderboard_view, "state", taken)
    monkeypatch.setattr(leaderboard_view.time, "sleep", lambda seconds: None)
    built = at_the_build(lambda: leaderboard_view.get_or_rebuild_leaderboard("board", build))
    assert built.held_to_its_deadline and built.claims == []


def test_with_redis_down_the_leaderboard_builds_but_can_be_stopped(monkeypatch, fills):
    """Its lock fails open, and filling() claims nothing: the build can't be stored anyway."""
    from api.leaderboard import leaderboard_view

    fills.down = True
    monkeypatch.setattr(leaderboard_view, "safe_cache_get", lambda key: None)
    monkeypatch.setattr(leaderboard_view, "state", fills)
    built = at_the_build(lambda: leaderboard_view.get_or_rebuild_leaderboard("board", build))
    assert built.held_to_its_deadline and built.claims == []


def test_the_landing_stats(monkeypatch):
    from api.common import landing_stats

    stats = landing_stats.LandingStats()
    monkeypatch.setattr(landing_stats, "cache", Cache())
    monkeypatch.setattr(stats, "_compute", build)
    assert claimed(lambda: stats.snapshot(["members"]), stats.CACHE_PREFIX + "members")

    monkeypatch.setattr(landing_stats, "cache", Cache(value=42))
    monkeypatch.setattr(stats, "_compute", not_built)
    assert a_hit(lambda: stats.snapshot(["members"])) == {"members": 42}


def test_with_the_cache_down_a_miss_builds_but_can_be_stopped(monkeypatch, fills):
    from api.common import landing_stats

    fills.down = True
    stats = landing_stats.LandingStats()
    monkeypatch.setattr(landing_stats, "cache", Cache())
    monkeypatch.setattr(stats, "_compute", build)
    built = at_the_build(lambda: stats.snapshot(["members"]))
    assert built.held_to_its_deadline and built.claims == []


def test_while_another_request_fills_it_a_miss_builds_but_can_be_stopped(monkeypatch, fills):
    from api.common import landing_stats

    stats = landing_stats.LandingStats()
    fills.keys[CLAIM + stats.CACHE_PREFIX + "members"] = 1
    monkeypatch.setattr(landing_stats, "cache", Cache())
    monkeypatch.setattr(stats, "_compute", build)
    with in_a_read(), pytest.raises(Built) as raised:
        stats.snapshot(["members"])
    assert raised.value.held_to_its_deadline


@pytest.mark.parametrize(
    ("module", "serializer", "key"),
    [
        ("api.dashboard.district.dash_district_serializer", "DistrictDetailsSerializer", "district"),
        ("api.dashboard.zonal.dash_zonal_serializer", "ZonalDetailsSerializer", "zone"),
    ],
)
def test_the_district_and_zone_rankings(monkeypatch, module, serializer, key):
    import importlib

    import django.core.cache

    found = importlib.import_module(module)
    monkeypatch.setattr(django.core.cache, "cache", Cache())
    monkeypatch.setattr(found.UserOrganizationLink, "objects", SimpleNamespace(filter=build))
    get_rank = getattr(found, serializer)().get_rank
    assert claimed(lambda: get_rank(None), f"dashboard:{key}_karma_ranking")

    monkeypatch.setattr(django.core.cache, "cache", Cache(value=[5, 3]))
    monkeypatch.setattr(found.UserOrganizationLink, "objects", SimpleNamespace(filter=not_built))
    place = SimpleNamespace(org=SimpleNamespace(district=SimpleNamespace(id=3, zone=SimpleNamespace(id=3))))
    assert a_hit(lambda: get_rank(place)) == 2


def test_the_active_user_count(monkeypatch):
    from api.dashboard.profile import profile_serializer

    monkeypatch.setattr(profile_serializer, "cache", Cache())
    monkeypatch.setattr(profile_serializer.User, "objects", SimpleNamespace(all=build))
    assert claimed(profile_serializer.get_active_user_count, profile_serializer.ACTIVE_USER_COUNT_CACHE_KEY)

    monkeypatch.setattr(profile_serializer, "cache", Cache(value=1234))
    monkeypatch.setattr(profile_serializer.User, "objects", SimpleNamespace(all=not_built))
    assert a_hit(profile_serializer.get_active_user_count) == 1234


@pytest.fixture
def campus_lead(monkeypatch):
    from api.dashboard.campus import analytics_views
    from utils.permission import JWTUtils

    monkeypatch.setattr(analytics_views, "get_campus_context", lambda request: (SimpleNamespace(id=7), None))
    # campus_staff_required reads the caller from the token: make it a Campus Lead.
    monkeypatch.setattr(JWTUtils, "fetch_user_id", staticmethod(lambda request: "u1"))
    monkeypatch.setattr(JWTUtils, "fetch_role", staticmethod(lambda request: ["Campus Lead"]))
    return analytics_views


@pytest.mark.parametrize(
    ("view", "model", "query", "name"),
    [
        ("CampusKarmaTrendAPI", "KarmaActivityLog", {"days": "30"}, "campus_karma_trend_7"),
        ("CampusGrowthAPI", "UserOrganizationLink", {}, "campus_growth_7"),
    ],
)
def test_the_campus_analytics(monkeypatch, campus_lead, view, model, query, name):
    monkeypatch.setattr(campus_lead, "cache", Cache())
    monkeypatch.setattr(getattr(campus_lead, model), "objects", SimpleNamespace(filter=build))
    get = getattr(campus_lead, view).get
    assert claimed(lambda: get(None, SimpleNamespace(query_params=query)), name)


def test_a_campus_trend_cached_empty_is_a_hit(monkeypatch, campus_lead):
    """A campus with no karma in the window caches []: that must not rebuild on every request."""
    cache = Cache()
    cache.get = lambda key, default=None: []
    monkeypatch.setattr(campus_lead, "cache", cache)
    monkeypatch.setattr(campus_lead.KarmaActivityLog, "objects", SimpleNamespace(filter=not_built))
    response = a_hit(lambda: campus_lead.CampusKarmaTrendAPI.get(None, SimpleNamespace(query_params={})))
    assert response.status_code == 200


def test_the_karma_feed(monkeypatch):
    from api.dashboard.profile import profile_view

    monkeypatch.setattr(profile_view, "cache", Cache())
    monkeypatch.setattr(profile_view.KarmaActivityLog, "objects", SimpleNamespace(filter=build))
    get = profile_view.KarmaFeedAPI.get
    assert claimed(lambda: get(None, None), f"karma_feed_{datetime.now().date()}")

    monkeypatch.setattr(profile_view, "cache", Cache(value={"top_user": {}, "top_college": {}}))
    monkeypatch.setattr(profile_view.KarmaActivityLog, "objects", SimpleNamespace(filter=not_built))
    assert a_hit(lambda: get(None, None)).status_code == 200


def test_the_mentor_scope_metrics(monkeypatch):
    from api.dashboard.mentor import dash_mentor_helper as helper

    campus = SimpleNamespace(
        mentor_tier=helper.MentorApplication.MentorTier.CAMPUS_MENTOR, org_id=7, org=SimpleNamespace(title="CET")
    )
    monkeypatch.setattr(
        helper.MentorApplication,
        "objects",
        SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(select_related=lambda *args: [campus])),
    )
    monkeypatch.setattr(
        helper.UserIgLink,
        "objects",
        SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(select_related=lambda *a: [])),
    )
    monkeypatch.setattr(helper, "cache", Cache())
    monkeypatch.setattr(helper, "_compute_campus_metrics", build)
    assert claimed(lambda: helper.get_mentor_overview("u1"), "mentor_dash_scope:CAMPUS_MENTOR:7")

    monkeypatch.setattr(helper, "cache", Cache(value={"members": 3}))
    monkeypatch.setattr(helper, "_compute_campus_metrics", not_built)
    assert a_hit(lambda: helper.get_mentor_overview("u1"))[0]["metrics"] == {"members": 3}
