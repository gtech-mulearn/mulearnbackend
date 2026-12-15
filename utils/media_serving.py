"""Serve uploaded media so a stored file can never run as a page.

Security audit H23 (P0.10). Uploaded files are served from the backend's own
origin with a Content-Type guessed from the file name, so an uploaded ".html"
(or an ".svg" with a script) opened directly ran on that origin. Files already
on disk keep their names, so the fix is applied when serving:

- Every response gets a sandboxing Content-Security-Policy (no scripts, no
  forms, no plugins, unique origin), except PDFs, which browsers refuse to
  render in a sandbox and which can't run script on the page's origin.
- Anything that isn't an image or a PDF is sent as a download.
- `nosniff` is always set, so a browser never guesses HTML from the bytes.
"""
import mimetypes

from django.views.static import serve

SANDBOX_CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"

# Shown inline. Everything else is a download.
INLINE_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/svg+xml",  # inline is safe only because of the sandbox CSP
    "image/x-icon",
    "image/vnd.microsoft.icon",
    "application/pdf",
})


def protect_media_response(response, path=None):
    """Add the headers above. `path` is the requested file.

    A 304 Not Modified has no Content-Type or Content-Encoding, and browsers
    merge its headers into the cached response. Its policy is therefore taken
    from the file name, as django.views.static.serve does for the full
    response, so revalidating a cached PNG or PDF doesn't turn it into a
    sandboxed download.
    """
    if response.status_code == 304 and path is not None:
        content_type, encoding = mimetypes.guess_type(str(path))
        content_type = (content_type or "application/octet-stream").lower()
    else:
        content_type = (response.get("Content-Type") or "").split(";")[0].strip().lower()
        encoding = response.get("Content-Encoding")

    response["X-Content-Type-Options"] = "nosniff"
    if content_type != "application/pdf":
        response["Content-Security-Policy"] = SANDBOX_CSP
    if content_type not in INLINE_TYPES or encoding:
        # A compressed file (x.html.gz) is served with its inner type plus
        # Content-Encoding; never show that inline either. Keep the filename
        # Django set ('inline; filename="x.html"').
        disposition = response.get("Content-Disposition") or ""
        filename = disposition.partition(";")[2].strip()
        response["Content-Disposition"] = f"attachment; {filename}" if filename else "attachment"
    return response


def serve_media(request, path, document_root=None, show_indexes=False):
    """django.views.static.serve with the headers above."""
    return protect_media_response(
        serve(request, path, document_root=document_root, show_indexes=show_indexes),
        path,
    )
