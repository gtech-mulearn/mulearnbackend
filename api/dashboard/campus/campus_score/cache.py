"""Campus leaderboard cache. The leaderboard itself is built in the scoring
phase; approve and revoke already clear its key so it never shows stale points."""
import logging

from django.core.cache import cache
from django.db import transaction

logger = logging.getLogger(__name__)

CAMPUS_LEADERBOARD_KEY = "leaderboard:campus_score"


def clear_leaderboard_cache_on_commit():
    def clear():
        try:
            cache.delete(CAMPUS_LEADERBOARD_KEY)
        except Exception:
            logger.warning("Could not clear %s", CAMPUS_LEADERBOARD_KEY, exc_info=True)

    transaction.on_commit(clear)
