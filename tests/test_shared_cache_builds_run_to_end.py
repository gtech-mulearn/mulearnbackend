"""A read that fills a shared cache runs to the end, past the request's deadline (issue 0033).

Stopped at 9 s every time, a slow build would never be cached, and every later request would build
and be stopped too. Each shared cache calls request_deadline.run_to_end() on a miss, before it
builds; a hit doesn't. Each test runs inside a request that can still be stopped and records
whether it had become unstoppable when the build began.
"""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from building_blocks import request_deadline


class Built(Exception):
    """Raised where the build starts, with whether the request could still be stopped then."""

    def __init__(self):
        super().__init__()
        self.stoppable = request_deadline.time_to_stop() is not None


def build(*args, **kwargs):
    raise Built()


@contextmanager
def in_a_read():
    token = request_deadline._budget.set(
        request_deadline._Budget(ends_at=request_deadline.time.monotonic() + 5, stoppable=True)
    )
    try:
        yield
    finally:
        request_deadline._budget.reset(token)


def build_starts_unstoppable(call) -> bool:
    with in_a_read():
        with pytest.raises(Built) as raised:
            call()
    return not raised.value.stoppable


class Cache:
    def __init__(self, value=None):
        self.value = value

    def get(self, key, default=None):
        return self.value if self.value is not None else default

    def set(self, *args, **kwargs):
        pass

    def add(self, *args, **kwargs):
        return True

    def delete(self, *args, **kwargs):
        pass


def test_the_ig_lists(monkeypatch):
    from utils import ig_members

    monkeypatch.setattr(ig_members, "ig_list_cache_key", lambda base_key: base_key)
    monkeypatch.setattr(ig_members, "cache", Cache())
    assert build_starts_unstoppable(lambda: ig_members.cached_ig_list("igs", build, 60))

    monkeypatch.setattr(ig_members, "cache", Cache(value=["cached"]))
    with in_a_read():
        assert ig_members.cached_ig_list("igs", build, 60) == ["cached"]
        assert request_deadline.time_to_stop() is not None


def test_cache_view_response(monkeypatch):
    import django.core.cache

    from utils.utils import cache_view_response

    monkeypatch.setattr(django.core.cache, "cache", Cache())

    @cache_view_response("shared", 60)
    def view(self, request):
        raise Built()

    assert build_starts_unstoppable(lambda: view(None, None))


def test_the_leaderboard_builder_but_not_the_waiters_fallback(monkeypatch):
    from api.leaderboard import leaderboard_view

    monkeypatch.setattr(leaderboard_view, "safe_cache_get", lambda key: None)
    monkeypatch.setattr(leaderboard_view, "state", Cache())
    assert build_starts_unstoppable(lambda: leaderboard_view.get_or_rebuild_leaderboard("board", build))

    # A request that waited for another's build and then builds without caching is a plain read.
    taken = Cache()
    taken.add = lambda *args, **kwargs: False
    monkeypatch.setattr(leaderboard_view, "state", taken)
    monkeypatch.setattr(leaderboard_view.time, "sleep", lambda seconds: None)
    assert not build_starts_unstoppable(lambda: leaderboard_view.get_or_rebuild_leaderboard("board", build))


def test_the_landing_stats(monkeypatch):
    from api.common.landing_stats import LandingStats

    stats = LandingStats()
    monkeypatch.setattr(stats, "_compute", build)
    assert build_starts_unstoppable(lambda: stats.refresh("members"))


@pytest.mark.parametrize(
    ("module", "serializer"),
    [
        ("api.dashboard.district.dash_district_serializer", "DistrictDetailsSerializer"),
        ("api.dashboard.zonal.dash_zonal_serializer", "ZonalDetailsSerializer"),
    ],
)
def test_the_district_and_zone_rankings(monkeypatch, module, serializer):
    import importlib

    import django.core.cache

    found = importlib.import_module(module)
    monkeypatch.setattr(django.core.cache, "cache", Cache())
    monkeypatch.setattr(found.UserOrganizationLink, "objects", SimpleNamespace(filter=build))
    assert build_starts_unstoppable(lambda: getattr(found, serializer)().get_rank(None))


def test_the_active_user_count(monkeypatch):
    from api.dashboard.profile import profile_serializer

    monkeypatch.setattr(profile_serializer, "cache", Cache())
    monkeypatch.setattr(profile_serializer.User, "objects", SimpleNamespace(all=build))
    assert build_starts_unstoppable(profile_serializer.get_active_user_count)


@pytest.mark.parametrize(
    ("view", "model"),
    [("CampusKarmaTrendAPI", "KarmaActivityLog"), ("CampusGrowthAPI", "UserOrganizationLink")],
)
def test_the_campus_analytics(monkeypatch, view, model):
    from api.dashboard.campus import analytics_views

    monkeypatch.setattr(analytics_views, "get_campus_context", lambda request: (SimpleNamespace(id=7), None))
    monkeypatch.setattr(analytics_views, "cache", Cache())
    monkeypatch.setattr(getattr(analytics_views, model), "objects", SimpleNamespace(filter=build))
    from utils.permission import JWTUtils

    # campus_staff_required reads the caller from the token: make it a Campus Lead.
    monkeypatch.setattr(JWTUtils, "fetch_user_id", staticmethod(lambda request: "u1"))
    monkeypatch.setattr(JWTUtils, "fetch_role", staticmethod(lambda request: ["Campus Lead"]))
    request = SimpleNamespace(query_params={})
    get = getattr(analytics_views, view).get
    assert build_starts_unstoppable(lambda: get(None, request))
