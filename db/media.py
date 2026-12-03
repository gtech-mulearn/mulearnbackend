"""
Uploaded images (media assets) and where they are used (attachments).

Schema: db-scripts alter-1.96 (media_asset, media_attachment).

- MediaAsset: one row per uploaded image. The backend makes `storage_key` (the
  R2 object path) when the upload is requested; the media worker writes the
  image there. The key is never sent to browsers: images are served by the
  worker at /v1/media/<id>.
- MediaAttachment: "this image is used by record X in slot Y". One record can
  have one image (IG cover) or an ordered list (a gallery), see
  utils/media_service.py.
"""
import uuid

from django.conf import settings
from django.db import models

from .user import User


class MediaStatus(models.TextChoices):
    PENDING = "PENDING"    # upload allowed, image not stored yet
    READY = "READY"        # stored in R2, not used by any record yet
    ATTACHED = "ATTACHED"  # used by at least one record
    DELETING = "DELETING"  # no longer used; cleanup deletes the object, then the row
    FAILED = "FAILED"      # upload went wrong; cleanup removes it


class MediaVisibility(models.TextChoices):
    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


# Allowed status changes. Anything else is a bug and raises InvalidMediaTransition.
ALLOWED_TRANSITIONS = {
    MediaStatus.PENDING: {MediaStatus.READY, MediaStatus.FAILED, MediaStatus.DELETING},
    MediaStatus.READY: {MediaStatus.ATTACHED, MediaStatus.DELETING},
    MediaStatus.ATTACHED: {MediaStatus.DELETING},
    MediaStatus.FAILED: {MediaStatus.DELETING},
    MediaStatus.DELETING: set(),
}


class InvalidMediaTransition(Exception):
    pass


class MediaAsset(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    upload_id = models.CharField(max_length=32, unique=True)
    owner = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, db_column="owner_id",
        related_name="media_assets",
    )
    purpose = models.CharField(max_length=64)
    storage_key = models.CharField(max_length=255, unique=True)
    status = models.CharField(max_length=10, choices=MediaStatus.choices, default=MediaStatus.PENDING)
    visibility = models.CharField(max_length=10, choices=MediaVisibility.choices, default=MediaVisibility.PUBLIC)
    mime_type = models.CharField(max_length=64, null=True, blank=True)
    size_bytes = models.PositiveIntegerField(null=True, blank=True)
    width = models.PositiveSmallIntegerField(null=True, blank=True)
    height = models.PositiveSmallIntegerField(null=True, blank=True)
    etag = models.CharField(max_length=128, null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    # owner = who may attach the upload; created_by/updated_by = audit trail.
    created_by = models.ForeignKey(
        User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
        related_name="media_asset_created_by",
    )
    updated_by = models.ForeignKey(
        User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
        related_name="media_asset_updated_by",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = False
        db_table = "media_asset"

    def move_to(self, new_status):
        """Set a new status, refusing changes the lifecycle does not allow."""
        if new_status == self.status:
            return
        if new_status not in ALLOWED_TRANSITIONS.get(self.status, set()):
            raise InvalidMediaTransition(f"{self.id}: {self.status} -> {new_status}")
        self.status = new_status


class MediaAttachment(models.Model):
    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    media = models.ForeignKey(
        MediaAsset, on_delete=models.RESTRICT, db_column="media_id",
        related_name="attachments",
    )
    target_type = models.CharField(max_length=64)
    target_id = models.CharField(max_length=64)
    role = models.CharField(max_length=64)
    sort_order = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = "media_attachment"
