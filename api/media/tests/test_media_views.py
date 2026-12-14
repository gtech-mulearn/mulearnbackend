"""
Media endpoints (api/media/views.py): input handling, permissions and status
codes. The service layer is replaced here; its database behaviour is covered
by utils/tests/test_media_service_db.py.
"""
from types import SimpleNamespace

import pytest
from rest_framework.test import APIRequestFactory

from api.media import views
from utils.media_service import MediaError

SECRET = "test-media-service-secret"
factory = APIRequestFactory()


@pytest.fixture(autouse=True)
def service_secret(settings):
    settings.MEDIA_SERVICE_SECRET = SECRET


# ── upload request (frontend) ──

@pytest.fixture
def upload(monkeypatch):
    """Call MediaUploadRequestAPI as a logged-in user, with login and service stubbed."""
    state = SimpleNamespace(allowed=True, calls=[], error=None)
    monkeypatch.setattr(views.MediaUploadRequestAPI, "authentication_classes", [])
    monkeypatch.setattr(views.MediaUploadRequestAPI, "permission_classes", [])
    monkeypatch.setattr(views.JWTUtils, "fetch_user_id", staticmethod(lambda request: "user-1"))

    def fake_create(purpose, files, user_id):
        state.calls.append((purpose.name, files, user_id))
        if state.error:
            raise MediaError(state.error)
        return [{"media_id": f"med_{i}", "upload_id": f"upl_{i}"} for i in range(len(files))]

    monkeypatch.setattr(views, "create_uploads", fake_create)

    def can_upload(request, target_id):
        state.target_id = target_id
        return state.allowed

    from utils import media_purposes
    for p in list(media_purposes.PURPOSES.values()):
        monkeypatch.setitem(media_purposes.PURPOSES, p.name, p.__class__(**{**p.__dict__, "can_upload": can_upload}))

    def _call(body):
        return views.MediaUploadRequestAPI.as_view()(factory.post("/api/v1/media/uploads/", body, format="json"))

    _call.state = state
    return _call


def test_single_file_body(upload):
    res = upload({"purpose": "ig_cover", "target_id": "ig-1", "content_type": "image/jpeg", "size_bytes": 10})
    assert res.status_code == 200
    body = res.data["response"]
    assert body["media_id"] == "med_0" and len(body["uploads"]) == 1
    assert upload.state.calls == [("ig_cover", [{"content_type": "image/jpeg", "size_bytes": 10}], "user-1")]
    assert upload.state.target_id == "ig-1"


def test_files_list_body(upload):
    files = [{"content_type": "image/png", "size_bytes": 1}, {"content_type": "image/webp", "size_bytes": 2}]
    res = upload({"purpose": "ig_cover", "files": files})
    body = res.data["response"]
    assert [u["media_id"] for u in body["uploads"]] == ["med_0", "med_1"]
    assert "media_id" not in body  # only the list for a files body
    assert upload.state.target_id is None  # no target = new record


def test_unknown_purpose(upload):
    res = upload({"purpose": "nope", "content_type": "image/jpeg", "size_bytes": 1})
    assert res.status_code == 400 and upload.state.calls == []


def test_no_permission(upload):
    upload.state.allowed = False
    res = upload({"purpose": "ig_cover", "target_id": "ig-1", "content_type": "image/jpeg", "size_bytes": 1})
    assert res.status_code == 403 and upload.state.calls == []


def test_bad_target_id(upload):
    res = upload({"purpose": "ig_cover", "target_id": ["x"], "content_type": "image/jpeg", "size_bytes": 1})
    assert res.status_code == 400


def test_service_error_is_shown(upload):
    upload.state.error = "File 1: larger than 5.0 MB"
    res = upload({"purpose": "ig_cover", "content_type": "image/jpeg", "size_bytes": 1})
    assert res.status_code == 400
    assert res.data["message"]["general"] == ["File 1: larger than 5.0 MB"]


# ── worker-only endpoints ──

def complete(monkeypatch, result, key=SECRET):
    def fake(upload_id, data):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(views, "complete_upload", fake)
    headers = {"HTTP_X_MEDIA_SERVICE_KEY": key} if key is not None else {}
    req = factory.post("/x/", {"media_id": "med_1"}, format="json", **headers)
    return views.MediaUploadCompleteAPI.as_view()(req, upload_id="upl_1")


@pytest.mark.parametrize("key", [None, "", "wrong", SECRET + "x"])
def test_complete_needs_service_key(monkeypatch, key):
    assert complete(monkeypatch, SimpleNamespace(id="med_1", status="READY"), key=key).status_code == 403


def test_complete_ok(monkeypatch):
    res = complete(monkeypatch, SimpleNamespace(id="med_1", status="READY"))
    assert res.status_code == 200 and res.data["response"] == {"media_id": "med_1", "status": "READY"}


def test_complete_unknown_is_404_and_conflict_is_409(monkeypatch):
    assert complete(monkeypatch, MediaError("Unknown upload")).status_code == 404
    assert complete(monkeypatch, MediaError("Upload details do not match")).status_code == 409


def test_service_key_unset_refuses_everything(monkeypatch, settings):
    settings.MEDIA_SERVICE_SECRET = ""
    assert complete(monkeypatch, SimpleNamespace(id="m", status="READY"), key="").status_code == 403


def test_resolve(monkeypatch):
    asset = SimpleNamespace(
        id="med_1", storage_key="interest_group/cover/a.webp", status="ATTACHED",
        visibility="PUBLIC", mime_type="image/webp",
    )
    monkeypatch.setattr(views, "resolve_public", lambda media_id: asset if media_id == "med_1" else None)
    view = views.MediaResolveAPI.as_view()
    ok = view(factory.get("/x/", HTTP_X_MEDIA_SERVICE_KEY=SECRET), media_id="med_1")
    assert ok.status_code == 200 and ok.data["response"]["storage_key"] == "interest_group/cover/a.webp"
    assert view(factory.get("/x/", HTTP_X_MEDIA_SERVICE_KEY=SECRET), media_id="med_2").status_code == 404
    assert view(factory.get("/x/"), media_id="med_1").status_code == 403
