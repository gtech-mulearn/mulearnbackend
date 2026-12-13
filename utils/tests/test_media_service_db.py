"""
Media lifecycle against a real MySQL database (utils/media_service.py).

Needs the media_asset/media_attachment tables (db-scripts alter-1.96) and at
least two users. Every test runs inside a transaction that is rolled back, so
nothing is left behind. Skipped unless MEDIA_DB_TESTS=1, e.g. against the
local Docker test database:

    MEDIA_DB_TESTS=1 DATABASE_HOST=127.0.0.1 DATABASE_PORT=3307 \
    DATABASE_NAME=mu_perf DATABASE_USER=root DATABASE_PASSWORD=... \
    python -m pytest utils/tests/test_media_service_db.py
"""
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import transaction
from django.utils import timezone

pytestmark = pytest.mark.skipif(os.environ.get("MEDIA_DB_TESTS") != "1", reason="set MEDIA_DB_TESTS=1")

from db.media import MediaAsset, MediaAttachment, MediaStatus  # noqa: E402
from db.user import User  # noqa: E402
from utils import media_service as ms  # noqa: E402
from utils.media_purposes import Purpose, get_purpose  # noqa: E402
from utils.tests import media_grant_vector as vector  # noqa: E402

COVER = get_purpose("ig_cover")
GALLERY = Purpose(
    name="test_gallery", folder="test/gallery", target_type="test_record", role="gallery_item",
    max_bytes=5 * 1024 * 1024, max_dimension=1600, max_count=3, can_upload=lambda r, t: True,
)
JPEG = {"content_type": "image/jpeg", "size_bytes": 1000}


class Rollback(Exception):
    pass


@pytest.fixture(autouse=True)
def grant_settings(settings):
    settings.MEDIA_GRANT_PRIVATE_KEY = vector.TEST_PRIVATE_KEY_PEM
    settings.MEDIA_GRANT_KEY_ID = vector.TEST_KEY_ID
    settings.MEDIA_WORKER_URL = "https://worker.example.org"
    settings.MEDIA_PUBLIC_BASE_URL = "https://media.example.org"


@pytest.fixture
def db_tx(django_db_blocker):
    """
    Use the configured database as-is (the models are managed=False, so a
    pytest-django test database would have no tables), inside a transaction
    that is always rolled back.
    """
    with django_db_blocker.unblock():
        with pytest.raises(Rollback):
            with transaction.atomic():
                yield
                raise Rollback


@pytest.fixture
def users(db_tx):
    ids = list(User.objects.values_list("id", flat=True)[:2])
    if len(ids) < 2:
        pytest.skip("needs two users in the database")
    # Uploads these users already have would count toward the quota; make
    # them FAILED for this test (rolled back afterwards).
    MediaAsset.objects.filter(owner_id__in=ids, status=MediaStatus.PENDING).update(
        status=MediaStatus.FAILED
    )
    return SimpleNamespace(a=ids[0], b=ids[1])


def upload_ready(purpose, user_id, n=1):
    """Request n uploads and complete them, as the worker would."""
    uploads = ms.create_uploads(purpose, [JPEG] * n, user_id)
    for u in uploads:
        asset = MediaAsset.objects.get(id=u["media_id"])
        ms.complete_upload(asset.upload_id, {
            "media_id": asset.id, "storage_key": asset.storage_key, "mime_type": "image/webp",
            "size_bytes": 500, "width": 800, "height": 600, "etag": '"e"',
        })
    return [u["media_id"] for u in uploads]


def status_of(media_id):
    return MediaAsset.objects.get(id=media_id).status


def slot(purpose, target_id):
    return list(
        MediaAttachment.objects.filter(target_type=purpose.target_type, target_id=target_id, role=purpose.role)
        .order_by("sort_order").values_list("media_id", flat=True)
    )


# ── uploads ──

def test_create_upload_makes_pending_row_and_grant(users):
    [u] = ms.create_uploads(COVER, [JPEG], users.a)
    asset = MediaAsset.objects.get(id=u["media_id"])
    assert asset.status == MediaStatus.PENDING
    assert asset.owner_id == users.a
    assert asset.created_by_id == users.a and asset.updated_by_id == users.a
    assert asset.storage_key.startswith("interest_group/cover/")
    assert asset.expires_at > timezone.now()
    assert u["upload_url"].endswith(f"/v1/uploads/{asset.upload_id}")
    assert u["upload_token"].count(".") == 2


def test_batch_is_all_or_nothing(users):
    before = MediaAsset.objects.count()
    with pytest.raises(ms.MediaError, match="File 2"):
        ms.create_uploads(GALLERY, [JPEG, {"content_type": "image/gif", "size_bytes": 10}], users.a)
    assert MediaAsset.objects.count() == before


def test_batch_over_max_count_refused(users):
    with pytest.raises(ms.MediaError, match="At most 3"):
        ms.create_uploads(GALLERY, [JPEG] * 4, users.a)


def test_too_large_refused(users):
    with pytest.raises(ms.MediaError, match="larger than 5.0 MB"):
        ms.create_uploads(COVER, [{"content_type": "image/png", "size_bytes": 6 * 1024 * 1024}], users.a)


def test_open_upload_limit(users):
    ms.create_uploads(GALLERY, [JPEG] * 3, users.a)
    for _ in range(5):
        ms.create_uploads(GALLERY, [JPEG] * 3, users.a)  # 18 open
    ms.create_uploads(COVER, [JPEG], users.a)  # 19
    ms.create_uploads(COVER, [JPEG], users.a)  # 20
    with pytest.raises(ms.MediaError, match="Too many unfinished uploads"):
        ms.create_uploads(COVER, [JPEG], users.a)
    ms.create_uploads(COVER, [JPEG], users.b)  # another user is not affected


def test_signing_failure_leaves_no_rows(users, monkeypatch):
    def boom(asset, purpose):
        raise ValueError("bad key")

    monkeypatch.setattr(ms.media_grants, "make_upload_grant", boom)
    before = MediaAsset.objects.count()
    with pytest.raises(ValueError):
        ms.create_uploads(COVER, [JPEG], users.a)
    assert MediaAsset.objects.count() == before


def test_unknown_user_refused(db_tx):
    with pytest.raises(ms.MediaError, match="User not found"):
        ms.create_uploads(COVER, [JPEG], "00000000-0000-0000-0000-000000000000")


# ── complete ──

def test_complete_is_idempotent(users):
    [media_id] = upload_ready(COVER, users.a)
    asset = MediaAsset.objects.get(id=media_id)
    assert asset.status == MediaStatus.READY
    assert (asset.width, asset.height, asset.size_bytes) == (800, 600, 500)
    again = ms.complete_upload(asset.upload_id, {"media_id": asset.id, "storage_key": asset.storage_key})
    assert again.status == MediaStatus.READY


def test_complete_must_match_the_upload(users):
    [u] = ms.create_uploads(COVER, [JPEG], users.a)
    asset = MediaAsset.objects.get(id=u["media_id"])
    with pytest.raises(ms.MediaError, match="do not match"):
        ms.complete_upload(asset.upload_id, {"media_id": asset.id, "storage_key": "other/key.webp"})
    with pytest.raises(ms.MediaError, match="Unknown upload"):
        ms.complete_upload("upl_" + "x" * 22, {})


# ── single image slot ──

def test_attach_replace_and_remove(users):
    target = "ig-test-1"
    first, second = upload_ready(COVER, users.a, 1) + upload_ready(COVER, users.a, 1)

    ms.set_attachments(COVER, target, first, users.a)
    assert slot(COVER, target) == [first]
    assert status_of(first) == MediaStatus.ATTACHED
    assert MediaAsset.objects.get(id=first).expires_at is None

    ms.set_attachments(COVER, target, second, users.a)  # replace
    assert slot(COVER, target) == [second]
    assert status_of(first) == MediaStatus.DELETING

    ms.set_attachments(COVER, target, second, users.a)  # same again: no change
    assert status_of(second) == MediaStatus.ATTACHED

    ms.set_attachments(COVER, target, None, users.a)  # remove
    assert slot(COVER, target) == []
    assert status_of(second) == MediaStatus.DELETING


def test_cannot_attach_someone_elses_upload(users):
    [media_id] = upload_ready(COVER, users.a)
    with pytest.raises(ms.MediaError, match="another user"):
        ms.set_attachments(COVER, "ig-test-1", media_id, users.b)


def test_cannot_attach_pending_expired_or_wrong_purpose(users):
    [pending] = [u["media_id"] for u in ms.create_uploads(COVER, [JPEG], users.a)]
    with pytest.raises(ms.MediaError, match="not finished"):
        ms.set_attachments(COVER, "ig-test-1", pending, users.a)

    [expired] = upload_ready(COVER, users.a)
    MediaAsset.objects.filter(id=expired).update(expires_at=timezone.now() - timedelta(seconds=1))
    with pytest.raises(ms.MediaError, match="expired"):
        ms.set_attachments(COVER, "ig-test-1", expired, users.a)

    [icon] = upload_ready(get_purpose("ig_icon"), users.a)
    with pytest.raises(ms.MediaError, match="not found"):
        ms.set_attachments(COVER, "ig-test-1", icon, users.a)


def test_attached_image_cannot_move_to_another_record(users):
    [media_id] = upload_ready(COVER, users.a)
    ms.set_attachments(COVER, "ig-test-1", media_id, users.a)
    with pytest.raises(ms.MediaError):
        ms.set_attachments(COVER, "ig-test-2", media_id, users.a)


def test_another_user_may_keep_an_existing_image(users):
    """An admin editing other IG fields re-sends the current cover; that is fine."""
    [media_id] = upload_ready(COVER, users.a)
    ms.set_attachments(COVER, "ig-test-1", media_id, users.a)
    ms.set_attachments(COVER, "ig-test-1", media_id, users.b)
    assert slot(COVER, "ig-test-1") == [media_id]


def test_failed_attach_changes_nothing(users):
    [good] = upload_ready(GALLERY, users.a)
    [other] = upload_ready(GALLERY, users.b)
    with pytest.raises(ms.MediaError):
        with transaction.atomic():
            ms.set_attachments(GALLERY, "rec-1", [good, other], users.a)
    assert slot(GALLERY, "rec-1") == []
    assert status_of(good) == MediaStatus.READY


# ── multi image slot ──

def test_gallery_add_reorder_remove(users):
    a, b, c = upload_ready(GALLERY, users.a, 3)
    ms.set_attachments(GALLERY, "rec-1", [a, b, c], users.a)
    assert slot(GALLERY, "rec-1") == [a, b, c]

    ms.set_attachments(GALLERY, "rec-1", [c, a, b], users.a)  # reorder
    assert slot(GALLERY, "rec-1") == [c, a, b]

    ms.set_attachments(GALLERY, "rec-1", [b], users.a)  # remove two
    assert slot(GALLERY, "rec-1") == [b]
    assert {status_of(a), status_of(c)} == {MediaStatus.DELETING}

    ms.set_attachments(GALLERY, "rec-1", [], users.a)
    assert slot(GALLERY, "rec-1") == []


def test_gallery_rejects_duplicates_and_too_many(users):
    a, b, c = upload_ready(GALLERY, users.a, 3)
    with pytest.raises(ms.MediaError, match="twice"):
        ms.set_attachments(GALLERY, "rec-1", [a, a], users.a)
    [d] = upload_ready(GALLERY, users.a)
    with pytest.raises(ms.MediaError, match="At most 3"):
        ms.set_attachments(GALLERY, "rec-1", [a, b, c, d], users.a)


# ── reading ──

def test_get_media_and_resolve(users):
    a, b = upload_ready(GALLERY, users.a, 2)
    [cover] = upload_ready(COVER, users.a)
    ms.set_attachments(GALLERY, "rec-1", [b, a], users.a)
    ms.set_attachments(COVER, "rec-2", cover, users.a)

    got = ms.get_media("test_record", ["rec-1", "rec-9"], "gallery_item")
    assert [m["media_id"] for m in got["rec-1"]] == [b, a]
    assert got["rec-1"][0]["url"] == f"https://media.example.org/v1/media/{b}"
    assert "rec-9" not in got

    assert ms.resolve_public(cover).storage_key.startswith("interest_group/cover/")
    [ready] = upload_ready(COVER, users.a)
    assert ms.resolve_public(ready) is None  # not attached: not served


def test_clear_target(users):
    a, b = upload_ready(GALLERY, users.a, 2)
    ms.set_attachments(GALLERY, "rec-1", [a, b], users.a)
    ms.clear_target("test_record", "rec-1")
    assert slot(GALLERY, "rec-1") == []
    assert {status_of(a), status_of(b)} == {MediaStatus.DELETING}


def test_shared_image_is_kept_until_its_last_use_is_removed(users):
    """An asset used in two places (allowed later) is only DELETING when the last use goes."""
    [media_id] = upload_ready(COVER, users.a)
    ms.set_attachments(COVER, "ig-test-1", media_id, users.a)
    # A second place uses the same asset (no API does this yet; set up directly).
    MediaAttachment.objects.create(media_id=media_id, target_type="test_record", target_id="rec-1", role="banner")

    ms.set_attachments(COVER, "ig-test-1", None, users.a)  # remove the first use
    assert status_of(media_id) == MediaStatus.ATTACHED  # still used by rec-1

    ms.clear_target("test_record", "rec-1")  # remove the last use
    assert status_of(media_id) == MediaStatus.DELETING
