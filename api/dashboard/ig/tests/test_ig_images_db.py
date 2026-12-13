"""
IG cover/icon through the normal IG create and edit requests, against a real
MySQL database (needs alter-1.96, users and at least one IG). Login is replaced;
the views, serializers, media service and database are real. Every test is
rolled back. Skipped unless MEDIA_DB_TESTS=1 (see utils/tests/test_media_service_db.py).
"""
import os

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

pytestmark = pytest.mark.skipif(os.environ.get("MEDIA_DB_TESTS") != "1", reason="set MEDIA_DB_TESTS=1")

import db.community_partner  # noqa: E402,F401  (registers IG.community_partner_links used by the serializer)
from api.dashboard.ig import dash_ig_view  # noqa: E402
from api.dashboard.ig.dash_ig_serializer import InterestGroupSerializer  # noqa: E402
from db.media import MediaAsset, MediaStatus  # noqa: E402
from db.task import InterestGroup  # noqa: E402
from db.user import User  # noqa: E402
from utils import media_service as ms  # noqa: E402
from utils.media_purposes import get_purpose  # noqa: E402
from utils.permission import JWTUtils  # noqa: E402
from utils.tests import media_grant_vector as vector  # noqa: E402
from utils.types import RoleType  # noqa: E402

factory = APIRequestFactory()


class Rollback(Exception):
    pass


@pytest.fixture(autouse=True)
def env(settings, monkeypatch, django_db_blocker):
    settings.MEDIA_GRANT_PRIVATE_KEY = vector.TEST_PRIVATE_KEY_PEM
    settings.MEDIA_GRANT_KEY_ID = vector.TEST_KEY_ID
    settings.MEDIA_WORKER_URL = "https://worker.example.org"
    settings.MEDIA_PUBLIC_BASE_URL = "https://media.example.org"
    with django_db_blocker.unblock():
        user_id = User.objects.values_list("id", flat=True).first()
        # Act as an admin with no login token.
        monkeypatch.setattr(JWTUtils, "fetch_user_id", staticmethod(lambda request: user_id))
        monkeypatch.setattr(JWTUtils, "fetch_role", staticmethod(lambda request: [RoleType.ADMIN.value]))
        monkeypatch.setattr(dash_ig_view.DiscordWebhooks, "general_updates", staticmethod(lambda *a, **k: None))
        for view in (dash_ig_view.InterestGroupAPI, dash_ig_view.InterestGroupGetAPI):
            monkeypatch.setattr(view, "authentication_classes", [])
            monkeypatch.setattr(view, "permission_classes", [])
        with pytest.raises(Rollback):
            with transaction.atomic():
                yield user_id
                raise Rollback


@pytest.fixture
def ig():
    ig = InterestGroup.objects.first()
    if ig is None:
        pytest.skip("needs an interest group in the database")
    return ig


def ready_image(purpose_name, user_id):
    [u] = ms.create_uploads(get_purpose(purpose_name), [{"content_type": "image/png", "size_bytes": 10}], user_id)
    asset = MediaAsset.objects.get(id=u["media_id"])
    ms.complete_upload(asset.upload_id, {
        "media_id": asset.id, "storage_key": asset.storage_key, "mime_type": "image/webp",
        "size_bytes": 5, "width": 10, "height": 10,
    })
    return asset.id


def patch(ig_id, body):
    req = factory.patch(f"/api/v1/dashboard/ig/get/{ig_id}/", body, format="json")
    return dash_ig_view.InterestGroupGetAPI.as_view()(req, pk=ig_id)


def fresh(ig_id):
    return InterestGroup.objects.get(id=ig_id)


def test_patch_sets_replaces_and_removes_cover(env, ig):
    first = ready_image("ig_cover", env)
    res = patch(ig.id, {"cover_media_id": first})
    assert res.status_code == 200, res.data
    out = res.data["response"]["interestGroup"]
    assert out["cover_media_id"] == first
    assert out["cover_image"] == f"https://media.example.org/v1/media/{first}"
    assert fresh(ig.id).cover_media_id == first

    second = ready_image("ig_cover", env)
    assert patch(ig.id, {"cover_media_id": second}).status_code == 200
    assert fresh(ig.id).cover_media_id == second
    assert MediaAsset.objects.get(id=first).status == MediaStatus.DELETING

    assert patch(ig.id, {"cover_media_id": None}).status_code == 200
    assert fresh(ig.id).cover_media_id is None
    assert MediaAsset.objects.get(id=second).status == MediaStatus.DELETING


def test_patch_without_image_fields_keeps_images(env, ig):
    icon = ready_image("ig_icon", env)
    patch(ig.id, {"icon_media_id": icon})
    assert patch(ig.id, {"about": "changed"}).status_code == 200
    assert fresh(ig.id).icon_media_id == icon


def test_bad_image_rolls_back_the_whole_edit(env, ig):
    old_about = ig.about
    pending = ms.create_uploads(get_purpose("ig_cover"), [{"content_type": "image/png", "size_bytes": 1}], env)
    res = patch(ig.id, {"about": "should not be saved", "cover_media_id": pending[0]["media_id"]})
    assert res.status_code == 400
    assert res.data["message"]["general"] == ["This image has not finished uploading"]
    assert fresh(ig.id).about == old_about


def test_wrong_slot_and_bad_format_refused(env, ig):
    icon = ready_image("ig_icon", env)
    assert patch(ig.id, {"cover_media_id": icon}).status_code == 400  # icon upload as cover
    res = patch(ig.id, {"cover_media_id": "imgz_old_style_key"})
    assert res.status_code == 400
    assert res.data["message"]["general"] == ["cover_media_id: Invalid media id"]


def test_create_with_images(env):
    cover = ready_image("ig_cover", env)
    icon = ready_image("ig_icon", env)
    req = factory.post("/api/v1/dashboard/ig/", {
        "name": "Media Test IG zz", "code": "MTZZ", "category": "coder", "status": "active",
        "cover_media_id": cover, "icon_media_id": icon,
    }, format="json")
    res = dash_ig_view.InterestGroupAPI.as_view()(req)
    assert res.status_code == 200, res.data
    out = res.data["response"]["interestGroup"]
    assert (out["cover_media_id"], out["icon_media_id"]) == (cover, icon)
    created = InterestGroup.objects.get(code="MTZZ")
    assert (created.cover_media_id, created.icon_media_id) == (cover, icon)


def test_create_with_bad_image_creates_nothing(env):
    req = factory.post("/api/v1/dashboard/ig/", {
        "name": "Media Test IG yy", "code": "MTYY", "category": "coder", "status": "active",
        "cover_media_id": "med_" + "Z" * 22,
    }, format="json")
    res = dash_ig_view.InterestGroupAPI.as_view()(req)
    assert res.status_code == 400
    assert not InterestGroup.objects.filter(code="MTYY").exists()


def test_list_loads_images_once_per_page(env):
    igs = list(InterestGroup.objects.all()[:10])
    if len(igs) < 3:
        pytest.skip("needs a few interest groups")
    with CaptureQueriesContext(connection) as ctx:
        data = InterestGroupSerializer(igs, many=True).data
    image_queries = [q for q in ctx.captured_queries if "media_attachment" in q["sql"]]
    assert len(image_queries) == 2  # cover + icon for the whole page
    assert all("cover_media_id" in row for row in data)
