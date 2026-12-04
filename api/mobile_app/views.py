from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers as s
from rest_framework.views import APIView

from utils.response import CustomResponse
from utils.utils import cache_view_response

from . import versions


def _platform_schema(platform):
    return inline_serializer(
        name=f"AppVersion{platform.capitalize()}",
        fields={
            "min_version": s.CharField(),
            "latest_version": s.CharField(),
            "store_url": s.CharField(),
        },
    )


APP_VERSION_SCHEMA = inline_serializer(
    name="AppVersionResponse",
    fields={platform: _platform_schema(platform) for platform in versions.PLATFORMS},
)


class AppVersionAPI(APIView):
    """
    Minimum and latest mobile app version per platform, and the store link.
    Located at /api/v1/app/version/

    Public: the app also checks it on the sign-in screen, so no token is read.
    Same answer for every caller, cached under one fixed key and cleared when
    an Admin saves (see api/dashboard/feature/feature_views.py).
    """

    authentication_classes = []
    permission_classes = []

    @cache_view_response(versions.CACHE_KEY, versions.CACHE_TTL)
    @extend_schema(
        tags=["App"],
        description=(
            "Public. Minimum and latest mobile app version (MAJOR.MINOR.PATCH) "
            "and store link per platform; \"\" when unset."
        ),
        responses={200: APP_VERSION_SCHEMA},
    )
    def get(self, request):
        return CustomResponse(response=versions.get_app_versions()).get_success_response()
