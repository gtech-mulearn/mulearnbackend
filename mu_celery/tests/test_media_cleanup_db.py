"""
Media cleanup (mu_celery/media_cleanup.py) against a real MySQL database.
The worker call is replaced. Rolled back after each test; skipped unless
MEDIA_DB_TESTS=1 (see utils/tests/test_media_service_db.py).
"""
import os
from datetime import timedelta

import pytest
from django.db import transaction
from django.utils import timezone

pytestmark = pytest.mark.skipif(os.environ.get("MEDIA_DB_TESTS") != "1", reason="set MEDIA_DB_TESTS=1")

from db.media import MediaAsset, MediaStatus  # noqa: E402
from db.user import User  # noqa: E402
from mu_celery import media_cleanup as mc  # noqa: E402
from utils import media_service as ms  # noqa: E402
from utils.media_purposes import get_purpose  # noqa: E402
from utils.tests import media_grant_vector as vector  # noqa: E402

COVER = get_purpose("ig_cover")


class Rollback(Exception):
    pass


@pytest.fixture(autouse=True)
def user_id(settings, django_db_blocker):
    settings.MEDIA_GRANT_PRIVATE_KEY = vector.TEST_PRIVATE_KEY_PEM
    settings.MEDIA_GRANT_KEY_ID = vector.TEST_KEY_ID
    settings.MEDIA_WORKER_URL = "https://worker.example.org"
    settings.MEDIA_PUBLIC_BASE_URL = "https://media.example.org"
    with django_db_blocker.unblock():
        with pytest.raises(Rollback):
            with transaction.atomic():
                yield User.objects.values_list("id", flat=True).first()
                raise Rollback


def new_asset(user_id, ready=True):
    [u] = ms.create_uploads(COVER, [{"content_type": "image/png", "size_bytes": 1}], user_id)
    asset = MediaAsset.objects.get(id=u["media_id"])
    if ready:
        ms.complete_upload(asset.upload_id, {
            "media_id": asset.id, "storage_key": asset.storage_key, "mime_type": "image/webp",
            "size_bytes": 1, "width": 1, "height": 1,
        })
    return asset.id


def status(media_id):
    row = MediaAsset.objects.filter(id=media_id).first()
    return row.status if row else None


def test_expire_moves_only_old_unattached(user_id):
    old_pending = new_asset(user_id, ready=False)
    old_ready = new_asset(user_id)
    fresh = new_asset(user_id)
    attached = new_asset(user_id)
    ms.set_attachments(COVER, "ig-x", attached, user_id)
    past = timezone.now() - timedelta(minutes=1)
    MediaAsset.objects.filter(id__in=[old_pending, old_ready]).update(expires_at=past)

    assert mc.expire_unfinished(dry_run=True) >= 2
    assert status(old_pending) == MediaStatus.PENDING  # dry run changed nothing
    mc.expire_unfinished()
    assert status(old_pending) == status(old_ready) == MediaStatus.DELETING
    assert status(fresh) == MediaStatus.READY
    assert status(attached) == MediaStatus.ATTACHED


def test_purge_deletes_rows_the_worker_confirmed(user_id):
    a, b = new_asset(user_id), new_asset(user_id)
    keys = dict(MediaAsset.objects.filter(id__in=[a, b]).values_list("id", "storage_key"))
    MediaAsset.objects.filter(id__in=[a, b]).update(status=MediaStatus.DELETING)
    asked = []

    def worker(batch, media_ids=()):
        asked.extend(batch)
        return {keys[a]}  # b failed on the worker side

    mc.purge_deleting(delete_objects=worker)
    assert keys[a] in asked and keys[b] in asked
    assert status(a) is None
    assert status(b) == MediaStatus.DELETING  # stays for the next run


def test_purge_dry_run_and_worker_failure_keep_rows(user_id):
    a = new_asset(user_id)
    MediaAsset.objects.filter(id=a).update(status=MediaStatus.DELETING)
    assert mc.purge_deleting(dry_run=True, delete_objects=lambda k, **kw: pytest.fail("called")) >= 1
    assert status(a) == MediaStatus.DELETING

    def broken(batch, **kw):
        raise mc.WorkerError("down")

    with pytest.raises(mc.WorkerError):
        mc.purge_deleting(delete_objects=broken)
    assert status(a) == MediaStatus.DELETING


def test_replaced_cover_is_cleaned_up(user_id):
    first, second = new_asset(user_id), new_asset(user_id)
    ms.set_attachments(COVER, "ig-x", first, user_id)
    ms.set_attachments(COVER, "ig-x", second, user_id)
    mc.purge_deleting(delete_objects=lambda keys, **kw: set(keys))
    assert status(first) is None
    assert status(second) == MediaStatus.ATTACHED
