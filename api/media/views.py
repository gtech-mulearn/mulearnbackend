"""
Media endpoints.

For the frontend (login JWT):
    POST uploads/                                  ask to upload 1..n images, get signed grants

For the media worker only (X-Media-Service-Key header):
    POST internal/uploads/<upload_id>/complete/    the image is stored in R2
    GET  internal/<media_id>/resolve/              where to read a public image from

The image bytes never pass through the backend. See utils/media_service.py
for the lifecycle and utils/media_purposes.py for what may be uploaded.
"""
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.views import APIView

from utils.media_purposes import get_purpose
from utils.media_service import MediaError, complete_upload, create_uploads, resolve_public
from utils.permission import CustomizePermission, JWTUtils, MediaServicePermission
from utils.response import CustomResponse


class MediaUploadRequestAPI(APIView):
    """
    Step 1 of an upload. Body:
        {"purpose": "ig_cover", "target_id": "<record id or omitted for a new record>",
         "content_type": "image/jpeg", "size_bytes": 2457600}
    or, for several images at once:
        {"purpose": "...", "target_id": "...", "files": [{"content_type": ..., "size_bytes": ...}, ...]}

    Returns {"uploads": [{media_id, upload_id, upload_url, upload_token, expires_in, max_bytes}, ...]}.
    For a single-file body the same fields are also given at the top level.
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=["Media"], description="Request signed grants to upload images to the media worker.")
    def post(self, request):
        data = request.data
        purpose = get_purpose(data.get("purpose"))
        if not purpose:
            return CustomResponse(general_message="Unknown purpose").get_failure_response()

        target_id = data.get("target_id")
        if target_id in ("", None):
            target_id = None
        elif not isinstance(target_id, str) or len(target_id) > 64:
            return CustomResponse(general_message="Invalid target_id").get_failure_response()

        if not purpose.can_upload(request, target_id):
            return CustomResponse(
                general_message="You do not have permission to upload this image"
            ).get_failure_response(status_code=403, http_status_code=status.HTTP_403_FORBIDDEN)

        single = "files" not in data
        files = (
            [{"content_type": data.get("content_type"), "size_bytes": data.get("size_bytes")}]
            if single else data.get("files")
        )
        try:
            uploads = create_uploads(purpose, files, JWTUtils.fetch_user_id(request))
        except MediaError as e:
            return CustomResponse(general_message=str(e)).get_failure_response()

        response = {"uploads": uploads}
        if single:
            response.update(uploads[0])
        return CustomResponse(response=response).get_success_response()


class MediaUploadCompleteAPI(APIView):
    """Called by the media worker after it stored the image. Safe to repeat."""
    authentication_classes = []
    permission_classes = [MediaServicePermission]

    @extend_schema(tags=["Media"], description="Media worker only: mark an upload as stored.")
    def post(self, request, upload_id):
        try:
            asset = complete_upload(upload_id, request.data)
        except MediaError as e:
            code = status.HTTP_404_NOT_FOUND if str(e) == "Unknown upload" else status.HTTP_409_CONFLICT
            return CustomResponse(general_message=str(e)).get_failure_response(
                status_code=code, http_status_code=code
            )
        return CustomResponse(
            response={"media_id": asset.id, "status": asset.status}
        ).get_success_response()


class MediaResolveAPI(APIView):
    """Called by the media worker when an image is not in its cache yet."""
    authentication_classes = []
    permission_classes = [MediaServicePermission]

    @extend_schema(tags=["Media"], description="Media worker only: storage key of a public image.")
    def get(self, request, media_id):
        asset = resolve_public(media_id)
        if not asset:
            return CustomResponse(general_message="Not found").get_failure_response(
                status_code=404, http_status_code=status.HTTP_404_NOT_FOUND
            )
        return CustomResponse(response={
            "media_id": asset.id,
            "storage_key": asset.storage_key,
            "status": asset.status,
            "visibility": asset.visibility,
            "mime_type": asset.mime_type,
        }).get_success_response()
