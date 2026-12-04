from drf_spectacular.utils import extend_schema
from rest_framework.views import APIView
from api.mobile_app import versions
from api.mobile_app.views import APP_VERSION_SCHEMA, APP_VERSION_UPDATE_SCHEMA
from db.settings import SystemSetting
from utils.permission import CustomizePermission, role_required
from utils.response import CustomResponse
from utils.types import RoleType
from utils.utils import DateTimeUtils


class GritMeterToggleAPI(APIView):
    """
    API endpoint for viewing and toggling the Grit Meter feature flag status.
    Located at /api/v1/dashboard/feature/grit-meter/
    Only users with the ADMIN role can modify (enable/disable) the feature flag.
    """
    authentication_classes = [CustomizePermission]

    def get(self, request):
        setting = SystemSetting.objects.filter(key="grit_meter_enabled").first()
        is_enabled = setting.value.lower() == "true" if setting else True
        return CustomResponse(response={"enabled": is_enabled}).get_success_response()

    @role_required([RoleType.ADMIN.value])
    def post(self, request):
        enabled = request.data.get("enabled")
        if enabled is None or not isinstance(enabled, bool):
            return CustomResponse(
                general_message="Invalid request body. 'enabled' (boolean) is required."
            ).get_failure_response()

        setting, created = SystemSetting.objects.get_or_create(
            key="grit_meter_enabled",
            defaults={
                "value": str(enabled).lower(),
                "created_at": DateTimeUtils.get_current_utc_time(),
                "updated_at": DateTimeUtils.get_current_utc_time(),
            },
        )
        if not created:
            setting.value = str(enabled).lower()
            setting.updated_at = DateTimeUtils.get_current_utc_time()
            setting.save()

        status_str = "enabled" if enabled else "disabled"
        return CustomResponse(
            general_message=f"Grit Meter system has been successfully {status_str}.",
            response={"enabled": enabled},
        ).get_success_response()


class AppVersionSettingsAPI(APIView):
    """
    Mobile app minimum/latest versions and store links, per platform.
    Located at /api/v1/dashboard/feature/app-version/
    Anyone signed in can read them (they are public at /api/v1/app/version/);
    only users with the ADMIN role can change them.
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=["Dashboard - Feature"],
        description=(
            "Mobile app minimum and latest version (MAJOR.MINOR.PATCH) and store "
            "link per platform; \"\" when unset. Same data as GET /api/v1/app/version/."
        ),
        responses={200: APP_VERSION_SCHEMA},
    )
    def get(self, request):
        return CustomResponse(response=versions.get_app_versions()).get_success_response()

    # extend_schema outermost: role_required's wrapper doesn't copy attributes.
    @extend_schema(
        tags=["Dashboard - Feature"],
        description=(
            "Admins only. Update mobile app versions. Leave out a platform or field "
            "to keep it; \"\" unsets it. Versions are MAJOR.MINOR.PATCH with "
            "minimum <= latest per platform; store links are http(s), at most 100 "
            "characters. Returns the saved settings; errors are in message.general "
            "and per field (message.<platform>.<field>)."
        ),
        request=APP_VERSION_UPDATE_SCHEMA,
        responses={200: APP_VERSION_SCHEMA},
    )
    @role_required([RoleType.ADMIN.value])
    def post(self, request):
        """
        Body: {"android": {"min_version", "latest_version", "store_url"}, "ios": {...}}.
        Leave out a platform or field to keep it; "" unsets it. Versions are
        MAJOR.MINOR.PATCH with minimum <= latest; store links are http(s), at
        most 100 characters. Saving clears the cached public GET.
        """
        general, fields = versions.update_app_versions(request.data)
        if general:
            return CustomResponse(
                message=fields, general_message=general
            ).get_failure_response()

        return CustomResponse(
            general_message="Mobile app versions saved.",
            response=versions.get_app_versions(),
        ).get_success_response()
