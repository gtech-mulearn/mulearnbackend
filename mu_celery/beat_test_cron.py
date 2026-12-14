"""Temporary task to check that Celery Beat runs on the server.

Beat fires `beat_test_counter` at the start of every minute (a crontab, so
scheduled() can name its slot). Each run adds 1 to a counter in Redis, so
the count goes 1, 2, 3, ... Read it at GET /api/v1/public/beat-test-count/
or in the celery worker logs.

Remove this file, its beat entry, its include line and the view once
beat is confirmed working.
"""

import logging

from celery import shared_task

from building_blocks.cache import state
from building_blocks.scheduling import scheduled

logger = logging.getLogger(__name__)

BEAT_TEST_COUNT_KEY = "beat_test_count"


@shared_task
@scheduled("beat-test-counter")
def beat_test_counter():
    # add() only sets the key if it is missing, so the first run starts at 0
    # and incr() makes it 1. timeout=None keeps the key forever.
    state.add(BEAT_TEST_COUNT_KEY, 0, timeout=None)
    count = state.incr(BEAT_TEST_COUNT_KEY)
    logger.info("beat_test_counter: count = %s", count)
    print(f"beat_test_counter: count = {count}", flush=True)
    return count
