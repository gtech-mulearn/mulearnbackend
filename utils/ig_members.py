"""Who counts as an Interest Group member, and the cached IG lists that show it.

Kept in its own module so the views and serializers that change learner
links (IG join/leave, campus chapters, profile, admin user edit, signup) can
clear the lists without importing api.dashboard.ig.dash_ig_view.

How the cached lists stay current
---------------------------------
The lists are cached under a *versioned* key, "<base>:<version>", where the
version lives in its own cache key (IG_LIST_VERSION_KEY). Invalidating bumps
the version instead of deleting the lists. That closes a race a plain delete
leaves open:

    1. a list request reads the version (v) and the old rows, and starts
       building the list;
    2. a join commits and invalidates;
    3. the first request finishes and writes its old list to the cache.

With a delete, step 3 puts the old count back for the whole TTL. With a
version, step 2 moves readers to v+1, so step 3 writes to "<base>:v", a key
nobody reads any more; it expires on its TTL.

What invalidates
----------------
- Saving or deleting a learner link through the ORM: the post_save /
  post_delete receivers in utils.apps (_connect_ig_list_signals). That also
  covers links removed by Django's cascade when a user or IG is deleted.
- bulk_create and QuerySet.update send no signals, so their callers (profile
  IG edit, admin user edits, signup) call invalidate_ig_list_cache()
  themselves.
"""
import secrets

from django.core.cache import cache
from django.db import transaction

from building_blocks import request_deadline

# A member is an active LEARNER link. Leaving only sets is_active=False and
# rejoining reactivates the same row, so inactive rows must not be counted;
# mentor/lead links are not members.
ACTIVE_LEARNER_FILTER = {"assignment_type": "LEARNER", "is_active": True}

# Base names of the lists InterestGroupListApi and PublicInterestGroupListApi
# cache (their whole payload, including every IG's member count). The key
# actually used is "<base>:<version>", see ig_list_cache_key().
IG_LIST_KEY_DASHBOARD_MEMBERS = "ig:list:dashboard:members"
IG_LIST_KEY_DASHBOARD_ANON = "ig:list:dashboard:anon"
IG_LIST_KEY_PUBLIC = "ig:list:public"
IG_LIST_CACHE_KEYS = (
    IG_LIST_KEY_DASHBOARD_MEMBERS,
    IG_LIST_KEY_DASHBOARD_ANON,
    IG_LIST_KEY_PUBLIC,
)

# The current list version. Stored without a timeout: it must outlive every
# list cached under it.
IG_LIST_VERSION_KEY = "ig:list:version"


def _current_version():
    """The list version, created if the cache has none (first use, a flush,
    or an eviction). A new version is a random 62-bit number rather than 0
    (or the clock, which on Windows only ticks every ~15 ms), so it won't
    match a version some list was cached under before the reset: that list
    would otherwise be served again until its TTL runs out."""
    version = cache.get(IG_LIST_VERSION_KEY)
    if version is None:
        # add() is a no-op if another process created it first; read back
        # whichever value won so every process uses the same one.
        cache.add(IG_LIST_VERSION_KEY, secrets.randbits(62), timeout=None)
        version = cache.get(IG_LIST_VERSION_KEY)
    return version


def ig_list_cache_key(base_key):
    """The key the list called base_key is cached under right now."""
    return f"{base_key}:{_current_version()}"


def cached_ig_list(base_key, build, ttl):
    """The cached list for base_key, built and cached on a miss.

    The version is read *before* build() reads the database: if a membership
    change commits while the list is being built, the version moves on and
    this (possibly old) result lands under a key no one reads again.
    A cache outage never fails the request: the list is then built and
    returned without caching."""
    try:
        key = ig_list_cache_key(base_key)
        data = cache.get(key)
    except Exception:
        return build()
    if data is None:
        # Every caller shares the list (issue 0033). Claimed by base_key, so one request fills a
        # list at a time even across a version change.
        with request_deadline.filling(base_key):
            data = build()
            try:
                cache.set(key, data, ttl)
            except Exception:
                pass
    return data


def _bump_version():
    try:
        try:
            cache.incr(IG_LIST_VERSION_KEY)
        except ValueError:
            # No version yet (never read, flushed or evicted). Creating one
            # is enough: a fresh random version matches no cached list.
            _current_version()
    except Exception:
        # Best effort: a cache outage must not fail the membership change;
        # the lists then expire on their TTL.
        pass


def invalidate_ig_list_cache():
    """Make the next list request rebuild every IG list, once the current
    transaction commits (immediately when there is none).

    After commit, not before: bumping earlier would let a request rebuild
    from the not-yet-committed (old) rows under the new version and cache
    them. On rollback nothing changed, so nothing is bumped."""
    transaction.on_commit(_bump_version)
