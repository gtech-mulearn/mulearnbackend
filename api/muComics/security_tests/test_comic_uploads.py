"""Comic uploads and media serving (security audit H23, P0.10).

No database: model lookups are mocked, and files go to a temporary
MEDIA_ROOT. Run with the in-memory SQLite environment.
"""
import io
import os
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import jwt
import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import SuspiciousFileOperation
from django.http import Http404
from django.test import RequestFactory, override_settings
from django.urls import resolve
from django.utils.http import http_date
from PIL import Image, PngImagePlugin
from rest_framework import serializers
from rest_framework.test import APIRequestFactory

from api.muComics.chapter import chapter_views as cv
from api.muComics.chapter.serializers import ChapterPageSerializer, ChapterWriteSerializer
from api.muComics.comic.serializers import ComicWriteSerializer
from api.muComics.uploads import (
    UploadRejected,
    clean_media_key,
    detect_upload,
)
from utils.media_serving import serve_media

USER_ID = "8f6c1e52-0000-4000-8000-000000000001"


# ── helpers ────────────────────────────────────────────────────────────────

def image_bytes(fmt="PNG", size=(4, 4)):
    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, format=fmt)
    return buf.getvalue()


PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
HTML = b"<html><body><script>alert(document.domain)</script></body></html>"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def upload(content, name="file.bin", content_type="application/octet-stream"):
    return SimpleUploadedFile(name, content, content_type=content_type)


def token():
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S%z")
    return jwt.encode(
        {"id": USER_ID, "muid": "u@mulearn", "roles": [], "expiry": expiry, "tokenType": "access"},
        settings.SECRET_KEY, algorithm="HS256",
    )


def post_upload(data):
    request = APIRequestFactory().post(
        "/x/", data, format="multipart", HTTP_AUTHORIZATION=f"Bearer {token()}"
    )
    return cv.ChapterUploadURLAPI.as_view()(request)


@pytest.fixture
def media_root():
    with tempfile.TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
        yield root


@pytest.fixture
def may_upload():
    with mock.patch.object(cv, "_upload_permission_error", return_value=None):
        yield


def stored_files(root):
    folder = os.path.join(root, "comics", "chapters")
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


# ── the type comes from the bytes ──────────────────────────────────────────

@pytest.mark.parametrize("fmt,ext", [("PNG", "png"), ("JPEG", "jpg"), ("GIF", "gif"), ("WEBP", "webp")])
def test_images_are_detected_by_their_bytes(fmt, ext):
    assert detect_upload(upload(image_bytes(fmt), "x.html", "text/html")) == ext


def test_pdf_is_detected_by_its_header():
    assert detect_upload(upload(PDF, "x.html", "text/html")) == "pdf"


def test_pdf_header_after_some_leading_bytes_is_accepted():
    assert detect_upload(upload(b"\n" * 100 + PDF)) == "pdf"


@pytest.mark.parametrize("content,name,ctype", [
    (HTML, "x.pdf", "application/pdf"),          # the audit's exploit
    (HTML, "x.png", "image/png"),
    (SVG, "x.svg", "image/svg+xml"),
    (b"\x00" * 2000 + PDF, "x.pdf", "application/pdf"),  # header too late
    (image_bytes("BMP"), "x.bmp", "image/bmp"),  # real image, not allowed
    (image_bytes("TIFF"), "x.tiff", "image/tiff"),
    (b"GIF89a" + HTML, "x.gif", "image/gif"),    # magic bytes only, not an image
])
def test_other_files_are_rejected(content, name, ctype):
    with pytest.raises(UploadRejected):
        detect_upload(upload(content, name, ctype))


def test_empty_file_is_rejected():
    with pytest.raises(UploadRejected):
        detect_upload(upload(b"", "x.pdf", "application/pdf"))


def png_with_text(text):
    """A valid PNG whose text chunk (early metadata) holds `text`."""
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", text)
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG", pnginfo=info)
    return buf.getvalue()


def jpeg_with_comment(comment):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="JPEG", comment=comment)
    return buf.getvalue()


@pytest.mark.parametrize("content,ext", [
    (png_with_text("%PDF-1.4 not really"), "png"),
    (jpeg_with_comment(b"%PDF-1.7"), "jpg"),
])
def test_image_with_pdf_signature_in_its_metadata_stays_an_image(content, ext):
    assert b"%PDF-" in content[:1024]
    assert detect_upload(upload(content, "x.pdf", "application/pdf")) == ext


def test_image_with_pdf_signature_keeps_the_image_size_limit():
    f = upload(png_with_text("%PDF-1.4"))
    f.size = 6 * 1024 * 1024
    with pytest.raises(UploadRejected, match="5 MB"):
        detect_upload(f)


def test_size_limits_follow_the_detected_type():
    big_png = upload(image_bytes())
    big_png.size = 6 * 1024 * 1024
    with pytest.raises(UploadRejected, match="5 MB"):
        detect_upload(big_png)
    big_pdf = upload(PDF + b"0" * 64)
    big_pdf.size = 21 * 1024 * 1024
    with pytest.raises(UploadRejected, match="20 MB"):
        detect_upload(big_pdf)
    pdf_over_image_limit = upload(PDF)
    pdf_over_image_limit.size = 10 * 1024 * 1024
    assert detect_upload(pdf_over_image_limit) == "pdf"


def test_detection_leaves_the_file_at_its_start():
    f = upload(image_bytes(), "x.png", "image/png")
    detect_upload(f)
    assert f.tell() == 0


# ── the upload endpoint ────────────────────────────────────────────────────

def test_html_sent_as_pdf_is_refused_and_not_stored(media_root, may_upload):
    response = post_upload({"file": upload(HTML, "x.html", "application/pdf")})
    assert response.status_code == 400 and response.data["hasError"] is True
    assert stored_files(media_root) == []


@pytest.mark.parametrize("content,name,ext", [
    (image_bytes(), "evil.html", ".png"),
    (PDF, "evil.html", ".pdf"),
    (image_bytes("JPEG"), "photo.JPEG", ".jpg"),
    (image_bytes(), "no_extension", ".png"),
])
def test_stored_name_uses_the_detected_extension(media_root, may_upload, content, name, ext):
    response = post_upload({"file": upload(content, name, "application/pdf")})
    assert response.data["hasError"] is False, response.data
    key = response.data["response"]["image_key"]
    assert key.startswith("comics/chapters/") and key.endswith(ext)
    assert os.path.isfile(os.path.join(media_root, *key.split("/")))
    assert stored_files(media_root) == [key.rsplit("/", 1)[1]]


def test_missing_file_is_refused(media_root, may_upload):
    assert post_upload({}).data["hasError"] is True


# ── who may upload ─────────────────────────────────────────────────────────

def _chapter(comic_id="c1", archived=False, comic_deleted=False):
    comic = SimpleNamespace(id=comic_id, deleted_at="x" if comic_deleted else None)
    status = cv.Comic.Status.ARCHIVED if archived else cv.Comic.Status.DRAFT
    return SimpleNamespace(comic=comic, comic_id=comic_id, status=status)


def _request(**data):
    return SimpleNamespace(data=data)


@pytest.fixture
def lookups():
    with mock.patch.object(cv, "has_role", return_value=False) as admin, \
            mock.patch.object(cv, "_edits_any_comic", return_value=False) as edits_any, \
            mock.patch.object(cv, "can_edit_comic", return_value=False) as can_edit, \
            mock.patch.object(cv.Chapter, "objects") as chapters, \
            mock.patch.object(cv.Comic, "objects") as comics:
        yield SimpleNamespace(admin=admin, edits_any=edits_any, can_edit=can_edit,
                              chapters=chapters, comics=comics)


def _find_chapter(lookups, chapter):
    lookups.chapters.filter.return_value.select_related.return_value.first.return_value = chapter


def test_user_who_edits_no_comic_is_refused(lookups):
    assert cv._upload_permission_error(_request(), USER_ID).status_code == 403


def test_editor_of_any_comic_may_upload_without_ids(lookups):
    lookups.edits_any.return_value = True
    assert cv._upload_permission_error(_request(), USER_ID) is None


def test_verified_admin_may_upload(lookups):
    lookups.admin.return_value = True
    assert cv._upload_permission_error(_request(), USER_ID) is None


def test_editor_of_another_comic_is_refused_for_this_chapter(lookups):
    lookups.edits_any.return_value = True  # edits some other comic
    _find_chapter(lookups, _chapter())
    assert cv._upload_permission_error(_request(chapter_id="ch1"), USER_ID).status_code == 403


def test_editor_of_this_comic_may_upload_to_its_chapter(lookups):
    lookups.can_edit.return_value = True
    _find_chapter(lookups, _chapter())
    assert cv._upload_permission_error(_request(chapter_id="ch1"), USER_ID) is None


def test_archived_chapter_is_refused(lookups):
    lookups.can_edit.return_value = True
    _find_chapter(lookups, _chapter(archived=True))
    assert cv._upload_permission_error(_request(chapter_id="ch1"), USER_ID).data["hasError"] is True


@pytest.mark.parametrize("chapter", [None, "deleted-comic"])
def test_missing_chapter_is_404(lookups, chapter):
    _find_chapter(lookups, _chapter(comic_deleted=True) if chapter else None)
    assert cv._upload_permission_error(_request(chapter_id="ch1"), USER_ID).status_code == 404


def test_chapter_of_a_different_comic_is_refused(lookups):
    lookups.can_edit.return_value = True
    _find_chapter(lookups, _chapter(comic_id="c1"))
    response = cv._upload_permission_error(_request(chapter_id="ch1", comic_id="c2"), USER_ID)
    assert response.data["hasError"] is True


def test_missing_comic_is_404(lookups):
    lookups.comics.filter.return_value.first.return_value = None
    assert cv._upload_permission_error(_request(comic_id="c9"), USER_ID).status_code == 404


def test_permission_is_checked_before_the_file_is_read(media_root):
    with mock.patch.object(cv, "has_role", return_value=False), \
            mock.patch.object(cv, "_edits_any_comic", return_value=False), \
            mock.patch.object(cv, "detect_upload") as detect:
        response = post_upload({"file": upload(PDF, "x.pdf", "application/pdf")})
    assert response.status_code == 403
    detect.assert_not_called()
    assert stored_files(media_root) == []


# ── stored keys ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", [
    "comics/chapters/0b7c3f0e-1a2b-4c3d-9e8f-001122334455.png",
    "comics/chapters/0b7c.JPEG",
    "comics/chapters/x.pdf",
    "https://cdn.example.com/comics/page-1.webp",
    "https://cdn.example.com/render?id=7",
    "  comics/chapters/x.gif  ",
])
def test_safe_keys_are_accepted(key):
    assert clean_media_key(key) == key.strip()


@pytest.mark.parametrize("key", [
    "comics/chapters/x.html",
    "comics/chapters/x.svg",
    "comics/chapters/x.png.html",
    "comics/chapters/x",
    "../../.env",
    "comics/../../.env.png",
    "comics/./x.png",
    "comics//x.png",
    "/etc/passwd.png",
    "comics\\x.png",
    "javascript:alert(1)//x.png",
    "data:image/png;base64,AAAA",
    "file:///etc/x.png",
    "C:/x.png",
    "https://",
    "comics/a b.png",
    "comics/x.png\x00.html",
    "comics/" + "a" * 260 + ".png",
    "comics/x.png\x7f",
    # URL delimiters: the browser would request x.html, not a .png
    "comics/chapters/x.html#.png",
    "comics/chapters/x.html?.png",
    # encoded traversal / encoded names
    "comics/%2e%2e/%2e%2e/.env.png",
    "comics/x.html%00.png",
    # malformed or host-less URLs
    "https://[::1/page.png",
    "https://[",
    "http://]/x.png",
    "https://:443/x.png",
    "",
    "   ",
    None,
    123,
])
def test_unsafe_keys_are_refused(key):
    with pytest.raises(UploadRejected):
        clean_media_key(key)


@pytest.mark.parametrize("key,expected", [
    ("HTTPS://cdn.example.com/x.png", "https://cdn.example.com/x.png"),
    ("Http://cdn.example.com/x.png", "http://cdn.example.com/x.png"),
])
def test_url_scheme_is_stored_lowercase(key, expected):
    # resolve_image_url passes only lowercase http(s):// through as a URL.
    assert clean_media_key(key) == expected


@pytest.mark.parametrize("bad_key", ["comics/chapters/x.html", "https://[::1/page.png"])
def test_register_refuses_unsafe_keys_before_creating_pages(bad_key):
    chapter = _chapter()
    with mock.patch.object(cv.Chapter, "objects") as chapters, \
            mock.patch.object(cv, "can_edit_comic", return_value=True), \
            mock.patch.object(cv.ChapterPage, "objects") as pages:
        chapters.filter.return_value.select_related.return_value.first.return_value = chapter
        request = APIRequestFactory().post(
            "/x/", {"image_keys": ["comics/chapters/ok.png", bad_key]},
            format="json", HTTP_AUTHORIZATION=f"Bearer {token()}",
        )
        response = cv.ChapterRegisterImagesAPI.as_view()(request, chapter_id="ch1")
    assert response.data["hasError"] is True
    pages.create.assert_not_called()


@pytest.mark.parametrize("bad_key", [
    "comics/chapters/x.html", "comics/x.svg", "javascript:alert(1)",
    "https://[::1/page.png", "comics/x.html#.png",
])
def test_serializers_turn_unsafe_keys_into_validation_errors(bad_key):
    with pytest.raises(serializers.ValidationError):
        ChapterPageSerializer().validate_image_key(bad_key)
    with pytest.raises(serializers.ValidationError):
        ChapterWriteSerializer().validate_cover_image_key(bad_key)
    with pytest.raises(serializers.ValidationError):
        ComicWriteSerializer().validate_cover_image_key(bad_key)


def test_serializers_keep_safe_and_empty_keys():
    assert ComicWriteSerializer().validate_cover_image_key(None) is None
    assert ChapterWriteSerializer().validate_cover_image_key("") == ""
    assert ChapterPageSerializer().validate_image_key(" comics/x.png ") == "comics/x.png"


# ── serving ────────────────────────────────────────────────────────────────

def serve(root, name, **headers):
    """The response headers (the response is closed: Windows keeps it open)."""
    response = serve_media(
        RequestFactory().get(f"/muback-media/{name}", **headers), name, document_root=root
    )
    try:
        return {"status": response.status_code, **dict(response.items())}
    finally:
        # Only the file: response.close() also sends request_finished, which
        # touches the database connection.
        getattr(response, "file_to_stream", None) and response.file_to_stream.close()


@pytest.fixture
def served_files():
    with tempfile.TemporaryDirectory() as root:
        files = {
            "x.html": HTML, "y.svg": SVG, "z.png": image_bytes(), "d.pdf": PDF,
            "a.html.gz": b"\x1f\x8b", "t.txt": b"hi", "j.js": b"alert(1)",
        }
        for name, content in files.items():
            with open(os.path.join(root, name), "wb") as f:
                f.write(content)
        yield root


def test_media_url_uses_the_protected_server():
    assert resolve("/muback-media/comics/chapters/x.png").func is serve_media


@pytest.mark.parametrize("name", ["x.html", "t.txt", "j.js", "a.html.gz"])
def test_non_media_files_are_downloads_in_a_sandbox(served_files, name):
    response = serve(served_files, name)
    assert response["Content-Disposition"].startswith("attachment")
    assert name in response["Content-Disposition"]
    assert "sandbox" in response["Content-Security-Policy"]
    assert response["X-Content-Type-Options"] == "nosniff"


def test_svg_is_inline_but_sandboxed(served_files):
    response = serve(served_files, "y.svg")
    assert response["Content-Disposition"].startswith("inline")
    assert "sandbox" in response["Content-Security-Policy"]


def test_images_stay_inline(served_files):
    response = serve(served_files, "z.png")
    assert response["Content-Disposition"].startswith("inline")
    assert response["X-Content-Type-Options"] == "nosniff"


def test_pdf_is_inline_without_sandbox(served_files):
    response = serve(served_files, "d.pdf")
    assert response["Content-Type"].startswith("application/pdf")
    assert response["Content-Disposition"].startswith("inline")
    assert "Content-Security-Policy" not in response
    assert response["X-Content-Type-Options"] == "nosniff"


# A 304 has no Content-Type; browsers merge its headers into the cached copy.

def revalidate(root, name):
    response = serve(root, name, HTTP_IF_MODIFIED_SINCE=http_date(2**31 - 1))
    assert response["status"] == 304
    return response


def test_revalidated_image_stays_inline(served_files):
    response = revalidate(served_files, "z.png")
    assert "attachment" not in response.get("Content-Disposition", "")
    assert response["X-Content-Type-Options"] == "nosniff"


def test_revalidated_pdf_stays_inline_without_sandbox(served_files):
    response = revalidate(served_files, "d.pdf")
    assert "attachment" not in response.get("Content-Disposition", "")
    assert "Content-Security-Policy" not in response


def test_revalidated_svg_keeps_its_sandbox(served_files):
    response = revalidate(served_files, "y.svg")
    assert "attachment" not in response.get("Content-Disposition", "")
    assert "sandbox" in response["Content-Security-Policy"]


@pytest.mark.parametrize("name", ["x.html", "t.txt", "j.js", "a.html.gz"])
def test_revalidated_non_media_files_stay_downloads_in_a_sandbox(served_files, name):
    response = revalidate(served_files, name)
    assert response["Content-Disposition"].startswith("attachment")
    assert "sandbox" in response["Content-Security-Policy"]
    assert response["X-Content-Type-Options"] == "nosniff"


def test_paths_outside_media_root_are_not_served(served_files):
    outside = os.path.join(os.path.dirname(served_files), "outside-secret.png")
    with open(outside, "wb") as f:
        f.write(image_bytes())
    try:
        with pytest.raises((Http404, SuspiciousFileOperation)):
            serve(served_files, "../outside-secret.png")
    finally:
        os.remove(outside)
    with pytest.raises(Http404):
        serve(served_files, "missing.png")
