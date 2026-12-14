"""Who counts as an Interest Group member, and the cached IG lists that show it.

Kept in its own module so the views and serializers that change learner
links (IG join/leave, campus chapters, profile, admin user edit, signup) can
clear the lists without importing api.dashboard.ig.dash_ig_view.
"""
from django.core.cache import cache
from django.db import transaction

# A member is an active LEARNER link. Leaving only sets is_active=False and
# rejoining reactivates the same row, so inactive rows must not be counted;
# mentor/lead links are not members.
ACTIVE_LEARNER_FILTER = {"assignment_type": "LEARNER", "is_active": True}

# The fixed keys InterestGroupListApi and PublicInterestGroupListApi cache
# their whole payload (including every IG's member count) under.
IG_LIST_KEY_DASHBOARD_MEMBERS = "ig:list:dashboard:members"
IG_LIST_KEY_DASHBOARD_ANON = "ig:list:dashboard:anon"
IG_LIST_KEY_PUBLIC = "ig:list:public"
IG_LIST_CACHE_KEYS = (
    IG_LIST_KEY_DASHBOARD_MEMBERS,
    IG_LIST_KEY_DASHBOARD_ANON,
    IG_LIST_KEY_PUBLIC,
)


def _delete_ig_list_cache():
    try:
        cache.delete_many(IG_LIST_CACHE_KEYS)
    except Exception:
        # Best effort, like the reads in _cached_ig_list: a cache outage must
        # not fail the membership change; the lists then expire on their TTL.
        pass


def invalidate_ig_list_cache():
    """Drop the cached IG lists once the current transaction commits
    (immediately when there is none). Deleting before the commit would let a
    concurrent list request rebuild from the old rows and cache them again;
    on rollback nothing changed, so nothing is deleted."""
    transaction.on_commit(_delete_ig_list_cache)
