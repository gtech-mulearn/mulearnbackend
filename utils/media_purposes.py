"""
Upload purposes: the only place that says what can be uploaded, where it is
stored and who may upload it.

The media worker has no list of its own: every rule it needs (storage key,
size limit, largest side) comes inside the signed upload grant
(utils/media_grants.py). Adding a new image feature = add a Purpose here and
accept its media id(s) in that feature's create/edit request (see
utils/media_service.set_attachments).

Fields:
    folder         R2 folder; objects are "<folder>/<uuid>.webp"
    target_type    media_attachment.target_type for records of this feature
    role           media_attachment.role (the slot on the record)
    max_bytes      largest original file the worker accepts
    max_dimension  the stored image is scaled down to fit this (px)
    max_count      1 = single image; more = ordered list (gallery)
    can_upload     can_upload(request, target_id) -> bool. target_id is None
                   when the record does not exist yet (create forms).
"""
from dataclasses import dataclass
from typing import Callable, Optional

from utils.types import RoleType

ALLOWED_CONTENT_TYPES = ("image/jpeg", "image/png", "image/webp")
MiB = 1024 * 1024


@dataclass(frozen=True)
class Purpose:
    name: str
    folder: str
    target_type: str
    role: str
    max_bytes: int
    max_dimension: int
    max_count: int
    can_upload: Callable[[object, Optional[str]], bool]


def _can_upload_ig_image(request, target_id):
    # Imported here: the IG views import this module through media_service.
    from api.dashboard.ig.dash_ig_view import _can_manage_ig
    from db.task import InterestGroup
    from utils.permission import JWTUtils

    roles = JWTUtils.fetch_role(request)
    if target_id is None:
        # New IG or IG request: the roles that may create one
        # (InterestGroupAPI.post and InterestGroupRequestAPI.post).
        return any(r in roles for r in (RoleType.ADMIN.value, RoleType.IG_LEAD.value, RoleType.COMPANY.value))
    ig = InterestGroup.objects.filter(id=target_id).first()
    return ig is not None and _can_manage_ig(roles, ig)


PURPOSES = {
    p.name: p
    for p in (
        Purpose(
            name="ig_cover", folder="interest_group/cover", target_type="interest_group",
            role="cover", max_bytes=5 * MiB, max_dimension=2000, max_count=1,
            can_upload=_can_upload_ig_image,
        ),
        Purpose(
            name="ig_icon", folder="interest_group/icon", target_type="interest_group",
            role="icon", max_bytes=5 * MiB, max_dimension=512, max_count=1,
            can_upload=_can_upload_ig_image,
        ),
    )
}


def get_purpose(name):
    return PURPOSES.get(name) if isinstance(name, str) else None
