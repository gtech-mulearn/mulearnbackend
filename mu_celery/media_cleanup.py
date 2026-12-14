"""
Remove images nothing uses any more (every 30 minutes, see CELERY_BEAT_SCHEDULE).

1. Uploads that were never finished or never saved on a record pass their
   expires_at: PENDING / READY / FAILED -> DELETING.
2. DELETING assets that no record uses are sent to the media worker in
   batches (POST <MEDIA_WORKER_URL>/internal/media/batch-delete). The worker
   deletes the R2 objects and answers with the keys it handled; only those
   rows are then removed. If the worker cannot be reached nothing is removed,
   the run fails, and the next run tries again.

MEDIA_CLEANUP_DRY_RUN=True (the default) only logs what would happen.
The backend holds no R2 credentials; only the worker can delete objects.
"""
import logging
from urllib.parse import urlsplit

import requests
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from db.media import MediaAsset, MediaStatus
from building_blocks.scheduling import scheduled

logger = logging.getLogger(__name__)

BATCH_SIZE = 100          # keys per worker call (the worker accepts up to 100)
MAX_BATCHES_PER_RUN = 20  # at most 2000 objects per run
WORKER_TIMEOUT_SECONDS = 30
BATCH_DELETE_PATH = "/internal/media/batch-delete"


class WorkerError(Exception):
    pass


def expire_unfinished(now=None, dry_run=False):
    """PENDING/READY/FAILED assets past expires_at -> DELETING. Returns how many."""
    now = now or timezone.now()
    expired = MediaAsset.objects.filter(
        status__in=[MediaStatus.PENDING, MediaStatus.READY, MediaStatus.FAILED],
        expires_at__lt=now,
    )
    if dry_run:
        return expired.count()
    return expired.update(status=MediaStatus.DELETING, updated_at=now)


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _worker_base_url():
    """
    MEDIA_WORKER_URL, refused unless it is https (http only for localhost),
    so the service secret is never sent in clear text.
    """
    url = settings.MEDIA_WORKER_URL.rstrip("/")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return url
    raise WorkerError("MEDIA_WORKER_URL must use https (http is allowed only for localhost)")


def _ask_worker_to_delete(keys, media_ids=()):
    """Worker deletes the objects (and drops cached copies of media_ids)."""
    res = requests.post(
        f"{_worker_base_url()}{BATCH_DELETE_PATH}",
        json={"keys": keys, "media_ids": list(media_ids)},
        headers={"X-Media-Service-Key": settings.MEDIA_SERVICE_SECRET},
        timeout=WORKER_TIMEOUT_SECONDS,
        # Never follow a redirect: it would resend the secret to another URL.
        # A 3xx then fails the status check below.
        allow_redirects=False,
    )
    if res.status_code != 200:
        raise WorkerError(f"worker answered HTTP {res.status_code}")
    try:
        payload = res.json()
    except ValueError as exc:
        raise WorkerError("worker answer is not JSON") from exc
    if not isinstance(payload, dict):
        raise WorkerError("worker answer is not an object")
    deleted = payload.get("deleted")
    if not isinstance(deleted, list) or not all(isinstance(k, str) for k in deleted):
        raise WorkerError("worker answer has no valid 'deleted' list")
    # Only trust keys we asked about.
    return set(deleted) & set(keys)


def purge_deleting(dry_run=False, delete_objects=_ask_worker_to_delete):
    """Delete DELETING assets' objects (via the worker), then their rows. Returns how many."""
    removed = 0
    seen = set()
    for _ in range(MAX_BATCHES_PER_RUN):
        batch = list(
            MediaAsset.objects.filter(status=MediaStatus.DELETING, attachments__isnull=True)
            .exclude(id__in=seen)
            .order_by("updated_at")
            .values_list("id", "storage_key")[:BATCH_SIZE]
        )
        if not batch:
            break
        seen.update(i for i, _ in batch)
        if dry_run:
            removed += len(batch)
            logger.info("media cleanup (dry run) would delete: %s", ", ".join(k for _, k in batch[:20]))
            continue

        deleted_keys = delete_objects([k for _, k in batch], media_ids=[i for i, _ in batch])
        ids = [i for i, k in batch if k in deleted_keys]
        with transaction.atomic():
            # Re-check under lock: a row that was attached meanwhile must stay.
            removed += MediaAsset.objects.filter(
                id__in=ids, status=MediaStatus.DELETING, attachments__isnull=True
            ).delete()[0]
    return removed


@shared_task
@scheduled("media-cleanup")
def media_cleanup():
    dry_run = settings.MEDIA_CLEANUP_DRY_RUN
    expired = expire_unfinished(dry_run=dry_run)
    try:
        removed = purge_deleting(dry_run=dry_run)
    except (requests.RequestException, WorkerError) as exc:
        # Raised, not swallowed: scheduled() records the run as failed, so a media worker that
        # stays down shows in the schedule heartbeat. The rows stay DELETING for the next run.
        logger.error("media cleanup stopped after expiring %s: %s", expired, exc)
        raise
    logger.info(
        "media cleanup %sdone: expired=%s %s=%s",
        "(dry run) " if dry_run else "", expired,
        "would_delete" if dry_run else "deleted", removed,
    )
    return {"dry_run": dry_run, "expired": expired, "deleted": removed}
