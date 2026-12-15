"""Locks, limiters, budgets and replay guards live on the state alias (issue 0071, ADR-043).

The default cache may evict any key, so a lock or a counter kept there can vanish under memory
pressure: two cron runs overlap, a rate limit resets, a budget refills. Nothing here touches Redis:
both aliases are in-memory caches.
"""

import ast
from pathlib import Path
from unittest import mock

import pytest
from django.core.cache import caches
from django.test import RequestFactory, override_settings

from building_blocks import cache as redis_cache

ROOT = Path(__file__).resolve().parents[2]
LEGACY = ("api", "utils", "mu_celery")
# New code is scanned too, so a lock or limiter can't regress there either.
SCANNED = (*LEGACY, "building_blocks", "modules")
# DRF throttles that count on the default cache unless a subclass sets ``cache``.
DRF_DEFAULT_CACHE_THROTTLES = {"AnonRateThrottle", "UserRateThrottle", "ScopedRateThrottle", "SimpleRateThrottle"}

# Operations that only make sense for state: an atomic claim (SETNX) or a counter.
STATE_OPERATIONS = {"add", "incr", "decr", "lock"}

# Cache-generation keys: a version that namespaces cached entries and is bumped to invalidate them.
# Losing one is safe by design, because a re-created version is a fresh random, clock or uuid value
# that matches no older entry, so it is cache data and may stay beside its entries on the evictable
# cache. Each entry is "<path>:<function>"; test_every_generation_key_entry_is_still_needed keeps
# the list from going stale.
GENERATION_KEYS = {
    "api/mobile_app/versions.py:cache_key",
    "utils/ig_members.py:_current_version",
    "utils/ig_members.py:_bump_version",
    "utils/permission.py:_verified_roles_version",
    "utils/permission.py:_bump_verified_roles",
    "utils/permission.py:_dynamic_access_version",
    "utils/permission.py:_bump_dynamic_access_version",
}

LOCAL = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "state-test-default"},
    "state": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "state-test-state"},
}


def legacy_sources():
    for package in SCANNED:
        if not (ROOT / package).is_dir():
            continue
        for path in sorted((ROOT / package).rglob("*.py")):
            if "tests" in path.relative_to(ROOT).parts or path.name.startswith("test_"):
                continue
            yield path


def default_cache_names(tree):
    """Names bound to django.core.cache.cache in a module, wherever the import is."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "django.core.cache":
            names |= {alias.asname or alias.name for alias in node.names if alias.name == "cache"}
    return names


def enclosing_functions(tree):
    """{id(node): name of the innermost function that contains it}."""
    owner = {}
    # ast.walk is breadth first, so an inner function overwrites the outer one's name.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                owner[id(child)] = node.name
    return owner


def state_operations_on_the_default_cache(allowed=GENERATION_KEYS):
    found = []
    for path in legacy_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = default_cache_names(tree)
        owner = enclosing_functions(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            target = node.func.value
            on_default = (isinstance(target, ast.Name) and target.id in names) or (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "caches"
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "default"
            )
            if on_default and node.func.attr in STATE_OPERATIONS:
                if f"{path.relative_to(ROOT).as_posix()}:{owner.get(id(node))}" in allowed:
                    continue
                found.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.func.attr}")
    return found


def throttles_on_the_default_cache():
    found = []
    for path in legacy_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            # A DRF throttle used directly: throttle_classes = [AnonRateThrottle].
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "throttle_classes" for t in node.targets
            ):
                for element in getattr(node.value, "elts", []):
                    name = getattr(element, "id", getattr(element, "attr", ""))
                    if name in DRF_DEFAULT_CACHE_THROTTLES:
                        found.append(f"{path.relative_to(ROOT)}:{node.lineno} throttle_classes uses {name}")
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [getattr(base, "id", getattr(base, "attr", "")) for base in node.bases]
            if not any(base.endswith("Throttle") for base in bases):
                continue
            cache_values = [
                statement.value
                for statement in node.body
                if isinstance(statement, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "cache" for t in statement.targets)
            ]
            # No cache of its own, or one pointed back at the default cache, counts on default.
            if not cache_values or any(_is_default_cache(value) for value in cache_values):
                found.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}")
    return found


def _is_default_cache(value):
    return (
        isinstance(value, ast.Subscript)
        and isinstance(value.value, ast.Name)
        and value.value.id == "caches"
        and isinstance(value.slice, ast.Constant)
        and value.slice.value == "default"
    )


def test_no_lock_counter_or_claim_uses_the_evictable_cache():
    assert state_operations_on_the_default_cache() == []


def test_every_generation_key_entry_is_still_needed():
    # Each entry must allow at least one call of its own: drop it and the scan finds more.
    allowed_today = len(state_operations_on_the_default_cache())
    stale = [
        entry
        for entry in sorted(GENERATION_KEYS)
        if len(state_operations_on_the_default_cache(allowed=GENERATION_KEYS - {entry})) == allowed_today
    ]

    assert stale == [], "these GENERATION_KEYS entries allow nothing any more: delete them"


def test_a_generation_key_entry_allows_only_its_own_function(tmp_path, monkeypatch):
    bad = tmp_path / "utils" / "bad.py"
    bad.parent.mkdir()
    bad.write_text(
        "from django.core.cache import cache\n"
        "def bump():\n    cache.incr('v')\n"
        "def lock():\n    cache.add('lock', 1)\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(globals(), "ROOT", tmp_path)

    assert state_operations_on_the_default_cache(allowed={"utils/bad.py:bump"}) == ["utils/bad.py:5 add"]


def test_every_throttle_counts_on_the_state_alias():
    assert throttles_on_the_default_cache() == []


def test_the_scan_sees_a_lock_on_the_default_cache(tmp_path, monkeypatch):
    bad = tmp_path / "api" / "bad.py"
    bad.parent.mkdir()
    bad.write_text("def f():\n    from django.core.cache import cache\n    cache.add('lock', 1)\n", encoding="utf-8")
    monkeypatch.setitem(globals(), "ROOT", tmp_path)

    assert state_operations_on_the_default_cache() == ["api/bad.py:3 add"]


# ── each moved call site ────────────────────────────────────────────────────


@pytest.fixture
def local_caches():
    with override_settings(CACHES=LOCAL):
        yield caches["default"], caches["state"]
        for alias in LOCAL:
            caches[alias].clear()


def test_the_push_budget_counts_on_state(local_caches):
    from api.push import throttle

    default, state = local_caches
    now = 60 * 1000 + 5.0

    assert throttle.reserve(3, 10, now=now) == 0
    assert state.get(throttle._window_key(now)) == 3
    assert default.get(throttle._window_key(now)) is None


@pytest.mark.parametrize(
    ("module", "task", "worker"),
    [
        ("mu_celery.org_aggregates_cron", "refresh_org_aggregates", "_refresh_org_aggregates"),
        (
            "mu_celery.learning_circle_aggregates_cron",
            "refresh_learning_circle_aggregates",
            "_refresh_learning_circle_aggregates",
        ),
    ],
)
def test_the_cron_locks_live_on_state(local_caches, module, task, worker):
    import importlib

    cron = importlib.import_module(module)
    default, state = local_caches

    with mock.patch.object(cron, worker, return_value=7):
        default.set(cron.LOCK_KEY, "1")
        assert getattr(cron, task)() == 7  # a key on the default cache isn't the lock

        state.set(cron.LOCK_KEY, "1")
        assert getattr(cron, task)() == -1


def test_the_leaderboard_rebuild_lock_lives_on_state(local_caches):
    from api.leaderboard import leaderboard_view

    default, state = local_caches
    seen = {}

    def build():
        seen["state"] = state.get("lock:board")
        seen["default"] = default.get("lock:board")
        return {"rows": []}

    assert leaderboard_view.get_or_rebuild_leaderboard("board", build) == {"rows": []}
    assert isinstance(seen["state"], str) and seen["state"]  # the lock's own token
    assert seen["default"] is None
    assert state.get("lock:board") is None  # released
    assert default.get("board") == '{"rows": []}'  # the board itself is cache


def test_the_leaderboard_lock_lasts_as_long_as_the_builds_claim_and_only_its_holder_lets_go(local_caches, monkeypatch):
    from api.leaderboard import leaderboard_view
    from building_blocks import request_deadline

    default, state = local_caches
    timeouts = []
    real_claim = leaderboard_view.claim

    def recording_claim(store, key, timeout):
        timeouts.append(timeout)
        return real_claim(store, key, timeout)

    monkeypatch.setattr(leaderboard_view, "claim", recording_claim)

    def build():
        # The build outran the lock: it lapsed, and another request holds it now.
        state.set("lock:board", "another request's token")
        return {"rows": []}

    assert leaderboard_view.get_or_rebuild_leaderboard("board", build) == {"rows": []}
    assert timeouts == [request_deadline.FILL_CLAIM_SECONDS]
    assert state.get("lock:board") == "another request's token"


def test_the_external_api_rate_limit_counts_on_state(local_caches):
    from api.common.external_api_views import rate_limit

    default, state = local_caches
    view = rate_limit(max_requests=2, time_window=60)(lambda self, request: "ok")
    request = RequestFactory().get("/x", REMOTE_ADDR="203.0.113.9")

    assert view(None, request) == "ok"
    assert view(None, request) == "ok"
    assert state.get("rate_limit_external_api_203.0.113.9") == 2
    assert default.get("rate_limit_external_api_203.0.113.9") is None
    assert view(None, request).status_code == 429


def test_the_campus_details_throttle_counts_on_state():
    from api.common.college_details_views import CampusDetailsRateThrottle

    assert CampusDetailsRateThrottle.cache is redis_cache.state


# ── review fixes: the ratchet covers new code and DRF's built-in throttles ──


def test_the_scan_covers_new_code_too():
    assert {"building_blocks", "modules"} <= set(SCANNED)


def test_the_scan_sees_a_drf_throttle_used_directly(tmp_path, monkeypatch):
    view = tmp_path / "api" / "views.py"
    view.parent.mkdir()
    view.write_text(
        "from rest_framework.throttling import AnonRateThrottle\nclass V:\n    throttle_classes = [AnonRateThrottle]\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(globals(), "ROOT", tmp_path)

    assert throttles_on_the_default_cache() == ["api/views.py:3 throttle_classes uses AnonRateThrottle"]


def test_the_scan_sees_a_throttle_pointed_at_the_default_cache(tmp_path, monkeypatch):
    view = tmp_path / "api" / "views.py"
    view.parent.mkdir()
    view.write_text(
        "from django.core.cache import caches\nfrom rest_framework.throttling import AnonRateThrottle\n"
        "class T(AnonRateThrottle):\n    cache = caches['default']\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(globals(), "ROOT", tmp_path)

    assert throttles_on_the_default_cache() == ["api/views.py:3 T"]


def test_drf_settings_name_no_built_in_throttle():
    from django.conf import settings

    configured = settings.REST_FRAMEWORK.get("DEFAULT_THROTTLE_CLASSES", ())
    assert not [name for name in configured if name.rsplit(".", 1)[-1] in DRF_DEFAULT_CACHE_THROTTLES]
