from celery import shared_task
from django.db import connections, router

from building_blocks.cache import state

from db.organization import Organization, UserOrganizationLink
from db.task import Wallet
from building_blocks.scheduling import scheduled

BATCH_SIZE = 500

# Guards against overlapping runs: this task is scheduled every 15 minutes
# (settings.CELERY_BEAT_SCHEDULE), but a full-table scan can outlast that on a
# large organization table, especially under the DB load this task exists to
# reduce. `state.add` is an atomic SETNX on the state Redis alias, which never
# evicts, so only one worker can hold the lock at a time. The timeout is a
# safety net below the schedule interval so a worker that crashes mid-run
# can't wedge the lock forever.
LOCK_KEY = "org_aggregates_cron_lock"
LOCK_TIMEOUT = 60 * 14


@shared_task
@scheduled("refresh-org-aggregates-cron")
def refresh_org_aggregates():
    """Recompute `organization.cached_total_karma` / `.cached_member_count`.

    These are denormalised so the organisation list/search endpoint can sort and
    paginate on them with an index instead of aggregating every member of every
    organisation on each request.

    One grouped pass over user_organization_link, not a correlated subquery per
    organisation. Organisations with no verified members are reset to zero so
    stale values cannot survive a member leaving.

    Safe to run repeatedly; returns the number of rows written, or -1 if a run
    was already in progress and this call skipped.
    """
    if not state.add(LOCK_KEY, "1", LOCK_TIMEOUT):
        return -1

    try:
        return _refresh_org_aggregates()
    finally:
        state.delete(LOCK_KEY)


def _verified_member_totals():
    """
    {org_id: (total_karma, member_count)} over each organisation's verified members.

    Each organisation/user pair counts once. user_organization_link allows
    duplicate rows for the same pair (a re-join, an import), and summing the
    wallet once per link row counted such a student's karma two or more times,
    which inflated college totals and ranks. The DISTINCT derived table removes
    the duplicates before the wallet join; wallet is one row per user, so the
    join itself never multiplies rows.
    """
    link = UserOrganizationLink._meta.db_table
    wallet = Wallet._meta.db_table
    sql = (
        f"SELECT pairs.org_id, COALESCE(SUM(w.karma), 0), COUNT(*) "
        f"FROM (SELECT DISTINCT org_id, user_id FROM {link} WHERE verified = %s) pairs "
        f"LEFT JOIN {wallet} w ON w.user_id = pairs.user_id "
        f"GROUP BY pairs.org_id"
    )
    with connections[router.db_for_read(UserOrganizationLink)].cursor() as cursor:
        cursor.execute(sql, [True])
        return {org_id: (int(karma), members) for org_id, karma, members in cursor.fetchall()}


def _refresh_org_aggregates():
    aggregates = _verified_member_totals()

    to_update = []
    org_rows = Organization.objects.only(
        "id", "cached_total_karma", "cached_member_count"
    ).iterator()
    for org in org_rows:
        karma, members = aggregates.get(org.id, (0, 0))
        if org.cached_total_karma != karma or org.cached_member_count != members:
            org.cached_total_karma = karma
            org.cached_member_count = members
            to_update.append(org)

    if to_update:
        Organization.objects.bulk_update(
            to_update,
            ["cached_total_karma", "cached_member_count"],
            batch_size=BATCH_SIZE,
        )

    return len(to_update)
