"""muComics uploads: what a file really is, and which stored keys are safe.

Security audit H23 (P0.10). The type of an upload comes from its bytes, never
from the client's file name or Content-Type, and the stored file always gets
the extension of that detected type. A file sent as "x.html" with
"Content-Type: application/pdf" used to be stored and served as HTML.
"""
from urllib.parse import urlparse

from PIL import Image

PDF_MAX_BYTES = 20 * 1024 * 1024
IMAGE_MAX_BYTES = 5 * 1024 * 1024

# The PDF header may follow a few bytes of junk; readers accept it anywhere in
# the first 1024 bytes. The stored file is named .pdf and served as a PDF, so
# whatever precedes the header is never treated as anything else.
_PDF_HEADER = b"%PDF-"
_PDF_HEADER_WINDOW = 1024

# Pillow format -> stored extension. MPO is the multi-picture JPEG some
# cameras write; it is a JPEG to every browser.
_IMAGE_FORMATS = {
    "JPEG": "jpg",
    "MPO": "jpg",
    "PNG": "png",
    "WEBP": "webp",
    "GIF": "gif",
}

# Extensions a stored file key may end in: what this module produces, plus
# "jpeg" for keys saved before it existed.
SAFE_KEY_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "webp", "gif", "pdf"})
MAX_KEY_LENGTH = 255


class UploadRejected(ValueError):
    """The upload is not an accepted file; the message is safe to show."""


def detect_upload(file_obj) -> str:
    """The extension ("pdf", "jpg", "png", "webp", "gif") the upload really is.

    Raises UploadRejected for anything else, or when the file is too large for
    its type. Leaves the file positioned at the start.
    """
    size = getattr(file_obj, "size", None)
    if size is None or size <= 0:
        raise UploadRejected("The file is empty.")
    if size > PDF_MAX_BYTES:
        raise UploadRejected("File must be under 20 MB.")

    try:
        file_obj.seek(0)
        head = file_obj.read(_PDF_HEADER_WINDOW)
    finally:
        file_obj.seek(0)

    if _PDF_HEADER in head:
        return "pdf"

    if size > IMAGE_MAX_BYTES:
        raise UploadRejected("Image file must be under 5 MB.")
    try:
        with Image.open(file_obj) as img:
            fmt = (img.format or "").upper()
            img.verify()
    except Exception:
        raise UploadRejected(
            "Unsupported file type. Only images (JPEG, PNG, WebP, GIF) and PDFs are allowed."
        )
    finally:
        file_obj.seek(0)

    ext = _IMAGE_FORMATS.get(fmt)
    if not ext:
        raise UploadRejected(
            "Unsupported image format. Only JPEG, PNG, WebP and GIF are allowed."
        )
    return ext


def clean_media_key(value) -> str:
    """A stored file reference: an uploaded file key or an http(s) URL.

    Refuses other URL schemes (javascript:, data:, file:), absolute and
    parent-relative paths, and keys whose extension isn't an image or a PDF,
    so a page or cover can't point at an uploaded HTML or SVG file.
    """
    if not isinstance(value, str):
        raise UploadRejected("File key must be a string.")
    key = value.strip()
    if not key:
        raise UploadRejected("File key must not be blank.")
    if len(key) > MAX_KEY_LENGTH:
        raise UploadRejected(f"File key must be at most {MAX_KEY_LENGTH} characters.")
    if any(ch.isspace() or ord(ch) < 32 for ch in key):
        raise UploadRejected("File key must not contain spaces or control characters.")

    if key.lower().startswith(("http://", "https://")):
        parsed = urlparse(key)
        if not parsed.netloc:
            raise UploadRejected("File URL must include a host.")
        return key

    if ":" in key:
        raise UploadRejected("File key must be an uploaded file or an http(s) URL.")
    parts = key.split("/")
    if key.startswith("/") or "\\" in key or any(p in ("", ".", "..") for p in parts):
        raise UploadRejected("File key must be a plain relative path.")
    name = parts[-1]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in SAFE_KEY_EXTENSIONS:
        raise UploadRejected("File key must be an image (JPEG, PNG, WebP, GIF) or a PDF.")
    return key
