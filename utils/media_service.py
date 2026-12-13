"""
Media lifecycle: request uploads, mark them stored, attach them to records,
and find them again.

    PENDING --(worker stored it)--> READY --(record saved with it)--> ATTACHED
       |                              |                                  |
       +--(expired / failed)----------+--(expired)--> DELETING <--(replaced/removed)

DELETING rows are removed by the cleanup task (mu_celery/media_cleanup.py),
which asks the worker to delete the object first. Nothing here deletes an R2
object inline, so a rolled-back request can never lose an image.

How a feature uses images (IG cover shown):
    upload:  POST /api/v1/media/uploads/ {"purpose": "ig_cover", ...}   (api/media/views.py)
    save:    the feature's own create/edit request sends the media id(s);
             inside its transaction it calls
             set_attachments(get_purpose("ig_cover"), ig.id, [media_id], user_id)
    read:    get_media("interest_group", [ig.id, ...], "cover")
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from db.media import MediaAsset, MediaAttachment, MediaStatus, MediaVisibility
from db.user import User
from utils import media_grants
from utils.media_purposes import ALLOWED_CONTENT_TYPES

PENDING_TTL = timedelta(minutes=15)     # time to finish the upload after asking
READY_TTL = timedelta(hours=24)         # time to save the record after uploading
MAX_OPEN_UPLOADS_PER_USER = 20          # PENDING uploads one user may have at once


class MediaError(Exception):
    """A request problem whose message can be shown to the user."""


# ─────────────────────────────── uploads ───────────────────────────────

def _check_file(purpose, f, index):
    label = f"File {index + 1}"
    if not isinstance(f, dict):
        raise MediaError(f"{label}: expected an object with content_type and size_bytes")
    content_type = f.get("content_type")
    size = f.get("size_bytes")
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise MediaError(f"{label}: only JPEG, PNG or WebP images are allowed")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise MediaError(f"{label}: size_bytes must be a positive whole number")
    if size > purpose.max_bytes:
        mb = round(purpose.max_bytes / 1024 / 1024, 1)
        raise MediaError(f"{label}: larger than {mb} MB")


def create_uploads(purpose, files, user_id, now=None):
    """
    Create one PENDING asset and one signed grant per file. All or nothing.
    Permission must already be checked (purpose.can_upload).
    Returns a list of dicts for the response, in the same order as `files`.
    """
    if not isinstance(files, list) or not files:
        raise MediaError("At least one file is required")
    if len(files) > purpose.max_count:
        raise MediaError(f"At most {purpose.max_count} image(s) allowed for {purpose.name}")
    for i, f in enumerate(files):
        _check_file(purpose, f, i)

    now = now or timezone.now()
    with transaction.atomic():
        # Lock the user's row so two requests at once cannot both pass the
        # quota check (works even when the user has no uploads yet).
        if not User.objects.select_for_update().filter(id=user_id).exists():
            raise MediaError("User not found")
        open_count = MediaAsset.objects.filter(
            owner_id=user_id, status=MediaStatus.PENDING, expires_at__gt=now
        ).count()
        if open_count + len(files) > MAX_OPEN_UPLOADS_PER_USER:
            raise MediaError("Too many unfinished uploads. Please wait a few minutes and try again")

        assets = [
            MediaAsset(
                id=media_grants.new_media_id(),
                upload_id=media_grants.new_upload_id(),
                owner_id=user_id,
                created_by_id=user_id,
                updated_by_id=user_id,
                purpose=purpose.name,
                storage_key=media_grants.new_storage_key(purpose),
                status=MediaStatus.PENDING,
                visibility=MediaVisibility.PUBLIC,
                expires_at=now + PENDING_TTL,
            )
            for _ in files
        ]
        MediaAsset.objects.bulk_create(assets)

        # Signed inside the transaction: if signing fails, the rows roll back
        # instead of filling the user's quota with uploads they never got.
        out = []
        for asset in assets:
            token, expires_in = media_grants.make_upload_grant(asset, purpose)
            out.append({
                "media_id": asset.id,
                "upload_id": asset.upload_id,
                "upload_url": media_grants.upload_url(asset.upload_id),
                "upload_token": token,
                "expires_in": expires_in,
                "max_bytes": purpose.max_bytes,
            })
    return out


def complete_upload(upload_id, data, now=None):
    """
    Called by the worker after the image is in R2. Idempotent: a repeat call for
    an upload that is already READY/ATTACHED succeeds without changes.
    Returns the asset; raises MediaError if the upload is unknown, does not
    match, or can no longer be completed.
    """
    now = now or timezone.now()
    with transaction.atomic():
        asset = MediaAsset.objects.select_for_update().filter(upload_id=upload_id).first()
        if not asset:
            raise MediaError("Unknown upload")
        if data.get("media_id") != asset.id or data.get("storage_key") != asset.storage_key:
            raise MediaError("Upload details do not match")
        if asset.status in (MediaStatus.READY, MediaStatus.ATTACHED):
            return asset
        if asset.status != MediaStatus.PENDING:
            raise MediaError(f"Upload can no longer be completed ({asset.status})")

        for field in ("size_bytes", "width", "height"):
            value = data.get(field)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise MediaError(f"'{field}' must be a positive whole number")
        mime_type = data.get("mime_type")
        if mime_type != "image/webp":
            raise MediaError("'mime_type' must be image/webp")
        etag = data.get("etag")
        if etag is not None and (not isinstance(etag, str) or len(etag) > 128):
            raise MediaError("'etag' is invalid")

        asset.move_to(MediaStatus.READY)
        asset.mime_type = mime_type
        asset.size_bytes = data["size_bytes"]
        asset.width = min(data["width"], 65535)
        asset.height = min(data["height"], 65535)
        asset.etag = etag
        asset.expires_at = now + READY_TTL
        asset.save(update_fields=[
            "status", "mime_type", "size_bytes", "width", "height", "etag", "expires_at", "updated_at",
        ])
        return asset


def resolve_public(media_id):
    """The asset the worker may serve publicly for `media_id`, or None."""
    if not media_grants.is_media_id(media_id):
        return None
    return MediaAsset.objects.filter(
        id=media_id, status=MediaStatus.ATTACHED, visibility=MediaVisibility.PUBLIC
    ).first()


# ───────────────────────────── attachments ─────────────────────────────

def parse_media_ids(value, purpose):
    """
    Check the media id list a client sent for one slot.
    Single-image purposes accept a media id or null; lists accept a list.
    Returns a list (empty = remove all).
    """
    if purpose.max_count == 1:
        if value is None or value == "":
            return []
        value = [value]
    if not isinstance(value, list):
        raise MediaError(f"Expected a list of media ids for {purpose.name}")
    if len(value) > purpose.max_count:
        raise MediaError(f"At most {purpose.max_count} image(s) allowed for {purpose.name}")
    if not all(media_grants.is_media_id(v) for v in value):
        raise MediaError("Invalid media id")
    if len(set(value)) != len(value):
        raise MediaError("The same image is listed twice")
    return value


def set_attachments(purpose, target_id, value, user_id, now=None):
    """
    Make the sent media id(s) the images of one slot on one record
    (purpose.target_type / target_id / purpose.role). `value` is what the client
    sent: a media id or None for single-image purposes, a list for multi-image
    ones (see parse_media_ids). The list order is the display order.
      - ids already in the slot stay (their order is updated);
      - new ids must be READY, uploaded by `user_id` for this purpose -> ATTACHED;
      - ids no longer in the slot are detached; an asset nothing uses -> DELETING.
    Must run inside the caller's transaction, after its permission checks.
    Raises MediaError (and changes nothing) if any id is not allowed.
    """
    media_ids = parse_media_ids(value, purpose)
    target_id = str(target_id)
    now = now or timezone.now()

    with transaction.atomic():
        current = list(
            MediaAttachment.objects.select_for_update()
            .filter(target_type=purpose.target_type, target_id=target_id, role=purpose.role)
        )
        current_by_media = {a.media_id: a for a in current}

        assets = {
            a.id: a
            for a in MediaAsset.objects.select_for_update().filter(id__in=media_ids)
        }
        for media_id in media_ids:
            asset = assets.get(media_id)
            if asset is None or asset.purpose != purpose.name:
                raise MediaError("Image not found. Please upload it again")
            if media_id in current_by_media:
                continue
            if str(asset.owner_id) != str(user_id):
                raise MediaError("This image was uploaded by another user")
            if asset.status == MediaStatus.PENDING:
                raise MediaError("This image has not finished uploading")
            if asset.status == MediaStatus.ATTACHED:
                raise MediaError("This image is already used elsewhere. Please upload it again")
            if asset.status != MediaStatus.READY or (asset.expires_at and asset.expires_at <= now):
                raise MediaError("This upload has expired. Please upload the image again")

        # Remove what is no longer listed.
        removed = [a for a in current if a.media_id not in media_ids]
        if removed:
            MediaAttachment.objects.filter(id__in=[a.id for a in removed]).delete()
            _release_unused([a.media_id for a in removed], user_id)

        # Keep / add, in the given order.
        for order, media_id in enumerate(media_ids):
            existing = current_by_media.get(media_id)
            if existing:
                if existing.sort_order != order:
                    existing.sort_order = order
                    existing.save(update_fields=["sort_order"])
                continue
            MediaAttachment.objects.create(
                media_id=media_id, target_type=purpose.target_type, target_id=target_id,
                role=purpose.role, sort_order=order,
            )
            asset = assets[media_id]
            asset.move_to(MediaStatus.ATTACHED)
            asset.expires_at = None
            asset.updated_by_id = user_id
            asset.save(update_fields=["status", "expires_at", "updated_by", "updated_at"])


def _release_unused(media_ids, user_id=None):
    """Mark assets that no attachment uses any more as DELETING."""
    still_used = set(
        MediaAttachment.objects.filter(media_id__in=media_ids).values_list("media_id", flat=True)
    )
    for asset in MediaAsset.objects.select_for_update().filter(id__in=set(media_ids) - still_used):
        asset.move_to(MediaStatus.DELETING)
        fields = ["status", "updated_at"]
        if user_id:
            asset.updated_by_id = user_id
            fields.append("updated_by")
        asset.save(update_fields=fields)


def clear_target(target_type, target_id, user_id=None):
    """Detach every image of a record (e.g. when the record is deleted)."""
    with transaction.atomic():
        rows = list(
            MediaAttachment.objects.select_for_update()
            .filter(target_type=target_type, target_id=str(target_id))
        )
        if rows:
            MediaAttachment.objects.filter(id__in=[a.id for a in rows]).delete()
            _release_unused([a.media_id for a in rows], user_id)


# ─────────────────────────────── reading ───────────────────────────────

def get_media(target_type, target_ids, role):
    """
    {target_id: [{"media_id", "url", "width", "height"}, ...]} in slot order,
    for many records in one query. Records without images are left out.
    """
    target_ids = [str(t) for t in target_ids]
    if not target_ids:
        return {}
    rows = (
        MediaAttachment.objects.filter(
            target_type=target_type, target_id__in=target_ids, role=role,
            media__status=MediaStatus.ATTACHED,
        )
        .order_by("target_id", "sort_order", "created_at", "id")
        .values_list("target_id", "media_id", "media__width", "media__height")
    )
    out = {}
    for target_id, media_id, width, height in rows:
        out.setdefault(target_id, []).append({
            "media_id": media_id,
            "url": media_grants.public_url(media_id),
            "width": width,
            "height": height,
        })
    return out
