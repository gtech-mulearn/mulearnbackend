from datetime import datetime, timedelta
from io import BytesIO

from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers as s
import qrcode
import requests
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.db.models import Prefetch
from PIL import Image
from rest_framework.views import APIView
from django.db.models import Sum
from django.core.cache import cache
from db.user import Role, UserRoleLink

from django.utils.timezone import now

from db.organization import UserOrganizationLink, Department
from db.task import InterestGroup, KarmaActivityLog, Level, UserIgLink, UserLvlLink
from db.user import (
    Role,
    Socials,
    User,
    UserDomains,
    UserEndgoals,
    UserRoleLink,
    UserSettings,
)
from api.dashboard.campus.campus_score import guards as campus_score_guards
from utils.permission import CustomizePermission, JWTUtils
from utils.response import CustomResponse
from utils.types import (
    OrganizationType,
    WebHookActions,
    WebHookCategory,
    TFPTasksHashtags,
)
from utils.utils import DiscordWebhooks
from django.contrib.auth.hashers import check_password

from . import profile_serializer
from .profile_serializer import LinkSocials, ResetPasswordSerialzier
from .profile_serializer import UserTermSerializer
from utils.public_endpoint import public_endpoint


class UserProfileEditView(APIView):
    authentication_classes = [CustomizePermission]

    @staticmethod
    def _get_user(user_id):
        """Fetch the user with all data needed by UserProfileEditSerializer
        pre-loaded in a single query set, avoiding per-call SQL round-trips
        for communities and department inside to_representation."""
        return (
            User.objects
            .select_related('district__zone__state__country')
            .prefetch_related(
                Prefetch(
                    'user_organization_link_user',
                    queryset=UserOrganizationLink.objects.select_related('department'),
                )
            )
            .filter(id=user_id)
            .first()
        )

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Profile Edit.",
        responses={200: profile_serializer.UserProfileEditSerializer},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = self._get_user(user_id)

        if not user:
            return CustomResponse(
                general_message="User Not Exists"
            ).get_failure_response()

        serializer = profile_serializer.UserProfileEditSerializer(user, many=False)

        return CustomResponse(response=serializer.data).get_success_response()

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Partially update User Profile Edit.",
        responses={200: profile_serializer.UserProfileEditSerializer},
    )
    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = self._get_user(user_id)

        if not user:
            return CustomResponse(
                general_message="User Not Exists"
            ).get_failure_response()

        serializer = profile_serializer.UserProfileEditSerializer(
            user, data=request.data, partial=True
        )

        if serializer.is_valid():
            serializer.save()

            # Re-fetch to reflect any updates made by save() (e.g. district FK).
            user = self._get_user(user_id)
            serializer = profile_serializer.UserProfileEditSerializer(user, many=False)

            DiscordWebhooks.general_updates(
                WebHookCategory.USER_NAME.value,
                WebHookActions.UPDATE.value,
                user_id,
            )

            return CustomResponse(response=serializer.data).get_success_response()

        return CustomResponse(response=serializer.errors).get_failure_response()

    @extend_schema(tags=['Dashboard - Profile'], description="Delete User Profile Edit.",
        responses={200: profile_serializer.UserProfileEditSerializer},
    )
    def delete(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        if refused := campus_score_guards.delete_or_conflict(
            User.objects.get(id=user_id),
            "Your account is linked to a campus submission, so it can't be deleted.",
        ):
            return refused

        return CustomResponse(
            general_message="User deleted successfully"
        ).get_success_response()


class UserProfileCoverView(APIView):
    authentication_classes = [CustomizePermission]

    MAX_COVER_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB

    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve User Profile Cover.",
        responses={200: profile_serializer.UserProfileSerializer},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()

        if not user:
            return CustomResponse(
                general_message="User not found"
            ).get_failure_response()

        return CustomResponse(
            response={"cover_pic": user.cover_pic}
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Profile'], description="Create User Profile Cover.",
        responses={200: profile_serializer.UserProfileSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()

        if not user:
            return CustomResponse(
                general_message="User not found"
            ).get_failure_response()

        cover = request.FILES.get("cover")

        if cover is None:
            return CustomResponse(
                general_message="No cover image provided"
            ).get_failure_response()

        if not cover.content_type.startswith("image/"):
            return CustomResponse(
                general_message="Expected an image file"
            ).get_failure_response()

        if cover.size > self.MAX_COVER_SIZE_BYTES:
            return CustomResponse(
                general_message="Cover image must be under 5 MB"
            ).get_failure_response()

        fs = FileSystemStorage()
        filename = f"user/cover/{user_id}.png"

        if fs.exists(filename):
            fs.delete(filename)

        fs.save(filename, cover)
        uploaded_url = user.cover_pic

        return CustomResponse(
            response={"cover_pic": uploaded_url}
        ).get_success_response()

    @extend_schema(tags=['Dashboard - Profile'], description="Delete User Profile Cover.",
        responses={200: profile_serializer.UserProfileSerializer},
    )
    def delete(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()

        if not user:
            return CustomResponse(
                general_message="User not found"
            ).get_failure_response()

        fs = FileSystemStorage()
        filename = f"user/cover/{user_id}.png"

        if not fs.exists(filename):
            return CustomResponse(
                general_message="No cover image found"
            ).get_failure_response()

        fs.delete(filename)

        return CustomResponse(
            general_message="Cover image removed successfully"
        ).get_success_response()


class UserIgEditView(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Ig Edit.",
        responses={200: profile_serializer.UserIgListSerializer},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        user_ig = InterestGroup.objects.filter(user_ig_link_ig__user_id=user_id,
    user_ig_link_ig__is_active=True,
    user_ig_link_ig__assignment_type=UserIgLink.AssignmentType.LEARNER).all()

        serializer = profile_serializer.UserIgListSerializer(user_ig, many=True)

        return CustomResponse(response=serializer.data).get_success_response()

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Partially update User Ig Edit.",
        responses={200: profile_serializer.UserIgEditSerializer},
    )
    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.get(id=user_id)

        old_ig_links = list(user.user_ig_link_user.all())
        old_ig_ids = set(link.ig_id for link in old_ig_links)
        old_role_links = list(user.user_role_link_user.all())
        old_role_ids = set(link.role_id for link in old_role_links)

        serializer = profile_serializer.UserIgEditSerializer(
            user, data=request.data
        )

        if not serializer.is_valid():
            return CustomResponse(response=serializer.errors).get_failure_response()

        serializer.save()
        new_ig_links = list(user.user_ig_link_user.all())
        new_ig_ids = set(link.ig_id for link in new_ig_links)

        old_ig_roles = set()
        for ig_id in old_ig_ids:
            ig = InterestGroup.objects.filter(id=ig_id).first()
            if ig:
                role = Role.objects.filter(title=ig.name).first()
                if role:
                    old_ig_roles.add(role.id)
        UserRoleLink.objects.filter(user=user, role_id__in=old_ig_roles).delete()


        new_ig_roles = set()
        for ig_id in new_ig_ids:
            ig = InterestGroup.objects.filter(id=ig_id).first()
            if ig:
                role = Role.objects.filter(title=ig.name).first()
                if role:
                    new_ig_roles.add(role.id)

        for role_id in new_ig_roles:
            if not UserRoleLink.objects.filter(user=user, role_id=role_id).exists():
                UserRoleLink.objects.create(
                    user=user,
                    role_id=role_id,
                    created_by=user,
                    verified=True,
                )

        DiscordWebhooks.general_updates(
            WebHookCategory.USER.value,
            WebHookActions.UPDATE.value,
            user_id,
        )
        return CustomResponse(
            general_message="Interest Group edited successfully"
        ).get_success_response()


@public_endpoint(
    reason="Public profile by muid (private ones refused in code); without a muid the code requires a login",
)
class UserProfileAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Profile.",
        responses={200: profile_serializer.UserProfileSerializer},
    )
    def get(self, request, muid=None):
        if not muid:
            JWTUtils.is_jwt_authenticated(request)
            user_muid = JWTUtils.fetch_muid(request)
        else:
            user_muid = muid

        user = (
            User.objects.prefetch_related(
                Prefetch(
                    "user_organization_link_user",
                    queryset=UserOrganizationLink.objects.select_related(
                        "org", "department"
                    ),
                ),
                Prefetch(
                    "user_role_link_user",
                    queryset=UserRoleLink.objects.select_related("role"),
                    to_attr="prefetched_roles",
                ),
                Prefetch(
                    "user_ig_link_user",
                    queryset=UserIgLink.objects.select_related("ig"),
                ),
            )
            # Everything the serializer reads through a one-to-one: level name
            # and is_public each cost a separate query without these.
            .select_related(
                "wallet_user", "user_lvl_link_user__level", "user_settings_user"
            )
            .get(muid=user_muid)
        )

        if muid:
            # Already loaded by select_related above.
            user_settings = getattr(user, "user_settings_user", None)
            if not user_settings or not user_settings.is_public:
                return CustomResponse(
                    general_message="Private Profile"
                ).get_failure_response()

        serializer = profile_serializer.UserProfileSerializer(user, many=False)

        return CustomResponse(response=serializer.data).get_success_response()


@public_endpoint(
    reason="Public profile: karma log by muid (private ones refused in code); without a muid the code requires a login",
)
class UserLogAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Log.",
        responses={200: profile_serializer.UserLogSerializer},
    )
    def get(self, request, muid=None):
        if muid is not None:
            user = User.objects.filter(muid=muid).first()

            if user is None:
                return CustomResponse(
                    general_message="Invalid muid"
                ).get_failure_response()

            user_settings = UserSettings.objects.filter(user_id=user).first()

            if not user_settings.is_public:
                return CustomResponse(
                    general_message="Private Profile"
                ).get_failure_response()
            user_id = user.id

        else:
            JWTUtils.is_jwt_authenticated(request)
            user_id = JWTUtils.fetch_user_id(request)

        # The response is the whole approved log (the frontend does not page
        # it), so only the three columns the serializer reads are loaded.
        karma_activity_log = (
            KarmaActivityLog.objects.filter(user=user_id, appraiser_approved=True)
            .select_related("task")
            .only("karma", "created_at", "task__title")
            .order_by("-created_at")
        )

        if karma_activity_log is None:
            return CustomResponse(
                general_message="No karma details available for user"
            ).get_success_response()

        serializer = profile_serializer.UserLogSerializer(karma_activity_log, many=True)

        return CustomResponse(response=serializer.data).get_success_response()


class ShareUserProfileAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Update Share User Profile.",
        responses={200: profile_serializer.ShareUserProfileUpdateSerializer},
    )
    def put(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user_settings = UserSettings.objects.filter(user_id=user_id).first()

        if user_settings is None:
            return CustomResponse(
                general_message="No data available"
            ).get_failure_response()

        serializer = profile_serializer.ShareUserProfileUpdateSerializer(
            user_settings, data=request.data, context={"request": request}
        )

        if serializer.is_valid():
            serializer.save()

            general_message = (
                "Unleash your vibe, share your profile!"
                if user_settings.is_public
                else "Embrace privacy, safeguard your profile."
            )

            return CustomResponse(
                general_message=general_message
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    # function for generating profile qr code

    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve Share User Profile.",
        responses={200: profile_serializer.ShareUserProfileUpdateSerializer},
    )
    def get(self, request, uuid=None):
        fs = FileSystemStorage()
        if uuid is not None:
            user = User.objects.filter(id=uuid).first()

            if user is None:
                return CustomResponse(
                    general_message="Invalid muid"
                ).get_failure_response()

            user_settings = UserSettings.objects.filter(user_id=user).first()

            if not user_settings.is_public:
                return CustomResponse(
                    general_message="Private Profile"
                ).get_failure_response()
            user_uuid = JWTUtils.fetch_user_id(request)
            data = f"{settings.FR_DOMAIN_NAME}/profile/{user_uuid}"

            # (A first QR image used to be rendered here and then discarded;
            # only the logo version below is saved.)
            logo_url = (
                f"{settings.FR_DOMAIN_NAME}/favicon.ico/"  # Replace with your logo URL
            )
            try:
                logo_response = requests.get(logo_url, timeout=(3, 10))
            except requests.exceptions.RequestException:
                logo_response = None

            if logo_response is not None and logo_response.status_code == 200:
                logo_image = Image.open(BytesIO(logo_response.content))
            else:
                return CustomResponse(
                    general_message="Failed to download the logo from the URL"
                ).get_failure_response()

            logo_width, logo_height = logo_image.size
            basewidth = 100
            wpercent = basewidth / float(logo_width)
            hsize = int((float(logo_height) * float(wpercent)))
            resized_logo = logo_image.resize((basewidth, hsize))

            QRcode = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H)

            QRcode.add_data(data)
            QRcolor = "black"
            QRimg = QRcode.make_image(fill_color=QRcolor, back_color="white").convert(
                "RGB"
            )

            pos = (
                (QRimg.size[0] - resized_logo.size[0]) // 2,
                (QRimg.size[1] - resized_logo.size[1]) // 2,
            )
            # image = Image.open(BytesIO("image_response.content"))
            QRimg.paste(resized_logo, pos)
            image_io = BytesIO()
            QRimg.save(image_io, format="PNG")
            image_io.seek(0)
            image_data: bytes = image_io.getvalue()
            file_path = f"user/qr/{user_uuid}.png"
            fs.exists(file_path) and fs.delete(file_path)
            file = fs.save(file_path, ContentFile(image_io.read()))

            return CustomResponse(
                general_message="QR code image with logo saved locally"
            ).get_success_response()


@public_endpoint(
    reason="Public profile: levels by muid (private ones refused in code); without a muid the code requires a login",
)
class UserLevelsAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Levels.",
        responses={200: profile_serializer.UserLevelSerializer},
    )
    def get(self, request, muid=None):
        if muid is not None:
            user = User.objects.filter(muid=muid).first()

            if user is None:
                return CustomResponse(
                    general_message="Invalid muid"
                ).get_failure_response()

            user_settings = UserSettings.objects.filter(user_id=user).first()

            if not user_settings.is_public:
                return CustomResponse(
                    general_message="Private Profile"
                ).get_failure_response()

            user_id = user.id
        else:
            JWTUtils.is_jwt_authenticated(request)
            user_id = JWTUtils.fetch_user_id(request)

        user_levels_link_query = Level.objects.all().order_by("level_order")
        serializer = profile_serializer.UserLevelSerializer(
            user_levels_link_query, many=True, context={"user_id": user_id}
        )

        return CustomResponse(response=serializer.data).get_success_response()


@public_endpoint(reason="Public profile: rank by muid")
class UserRankAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Rank.",
        responses={200: profile_serializer.UserRankSerializer},
    )
    def get(self, request, muid):
        user = User.objects.filter(muid=muid).select_related("wallet_user").first()

        if user is None:
            return CustomResponse(general_message="Invalid muid").get_failure_response()

        roles = list(
            UserRoleLink.objects.filter(user=user).values_list("role__title", flat=True)
        )

        serializer = profile_serializer.UserRankSerializer(
            user, many=False, context={"roles": roles}
        )
        return CustomResponse(response=serializer.data).get_success_response()


@public_endpoint(
    reason="Public profile: social links by muid (private ones refused in code); without a muid the code requires a login",
)
class GetSocialsAPI(APIView):
    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve Get Socials.",
        responses={200: profile_serializer.LinkSocials},
    )
    def get(self, request, muid=None):
        if muid is not None:
            user = User.objects.filter(muid=muid).first()
            if user is None:
                return CustomResponse(
                    general_message="Invalid muid"
                ).get_failure_response()

            user_settings = UserSettings.objects.filter(user_id=user).first()

            if not user_settings.is_public:
                return CustomResponse(
                    general_message="Private Profile"
                ).get_failure_response()

            user_id = user.id
        else:
            JWTUtils.is_jwt_authenticated(request)
            user_id = JWTUtils.fetch_user_id(request)

        social_instance = Socials.objects.filter(user_id=user_id).first()

        serializer = LinkSocials(instance=social_instance)

        return CustomResponse(response=serializer.data).get_success_response()


class SocialsAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Profile'], description="Update Socials.",
        responses={200: OpenApiResponse(description="Success")},
    )
    def put(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        social_instance = Socials.objects.filter(user_id=user_id).first()

        serializer = LinkSocials(
            instance=social_instance, data=request.data, context={"request": request}
        )

        if serializer.is_valid():
            if serializer.instance is None:
                # Accounts created outside registration have no socials row;
                # without one, save() falls into create() with no user and
                # fails on the NOT NULL user_id.
                serializer.instance = Socials.objects.create(
                    user_id=user_id, created_by_id=user_id, updated_by_id=user_id
                )
            serializer.save()

            return CustomResponse(
                general_message="Socials Updated"
            ).get_success_response()

        return CustomResponse(response=serializer.errors).get_failure_response()


class ResetPasswordAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Profile'], description="Create Reset Password.",
        responses={200: OpenApiResponse(description="Success")},
    )
    def post(self, request):
        user_muid = JWTUtils.fetch_muid(request)
        user = User.objects.filter(muid=user_muid).first()

        if user is None:
            return CustomResponse(
                general_message="No user data available"
            ).get_failure_response()

        serializer = ResetPasswordSerialzier(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(response=serializer.errors).get_failure_response()

        current_password = serializer.validated_data.get("current_password")
        new_password = serializer.validated_data.get("password")

        if not check_password(current_password, user.password):
            return CustomResponse(
                general_message="Current Password is incorrect"
            ).get_failure_response()

        hashed_pwd = make_password(new_password)

        user.password = hashed_pwd
        user.save()
        return CustomResponse(
            general_message="New Password Saved Successfully"
        ).get_success_response()


@public_endpoint(reason="Shared profile QR code (private profiles refused in code)")
class QrcodeRetrieveAPI(APIView):
    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve Qrcode Retrieve.",
        responses={200: profile_serializer.UserShareQrcode},
    )
    def get(self, request, uuid):
        try:
            user = User.objects.prefetch_related().get(
                id=uuid or JWTUtils.fetch_user_id(request)
            )

            user_settings = UserSettings.objects.filter(user_id=user).first()

            if not user_settings.is_public:
                return CustomResponse(
                    general_message="Private Profile"
                ).get_failure_response()

            serializer = profile_serializer.UserShareQrcode(
                user, many=False, context={"request": request}
            )

            return CustomResponse(response=serializer.data).get_success_response()

        except User.DoesNotExist:
            return CustomResponse(
                response="The given UUID seems to be invalid"
            ).get_failure_response()


@public_endpoint(reason="Public profile: badges by muid")
class BadgesAPI(APIView):
    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve Badges.",
        responses={200: inline_serializer("ProfileBadgesResponse", fields={
            "full_name": s.CharField(),
            "completed_tasks": s.ListField(child=s.CharField()),
        })},
    )
    def get(self, request, muid):
        try:
            user = User.objects.get(muid=muid)
            hastags = TFPTasksHashtags.get_all_values()
            response_data = {"full_name": user.full_name, "completed_tasks": []}
            # One query for all hashtags (was one per hashtag). For each
            # hashtag the lowest-id log wins, the row .first() returned.
            first_title = {}
            for tag, title in (
                KarmaActivityLog.objects.filter(user=user, task__hashtag__in=hastags)
                .order_by("pk")
                .values_list("task__hashtag", "task__title")
            ):
                first_title.setdefault(tag, title)
            for tag in hastags:
                if tag in first_title:
                    response_data["completed_tasks"].append(first_title[tag])
            return CustomResponse(response=response_data).get_success_response()
        except User.DoesNotExist:
            return CustomResponse(
                response="The given muid seems to be invalid"
            ).get_failure_response()


class UsertermAPI(APIView):
    # Security audit (M13): login required, and a user may only read or approve
    # their own terms. The muid stays in the URL for compatibility but must
    # match the token's muid.
    permission_classes = [CustomizePermission]

    @staticmethod
    def _not_self(request, muid):
        if muid != JWTUtils.fetch_muid(request):
            return CustomResponse(
                general_message="You can only manage your own user terms."
            ).get_unauthorized_response()
        return None

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Create Userterm.",
        responses={200: UserTermSerializer},
    )
    def post(self, request, muid):
        if denied := self._not_self(request, muid):
            return denied
        try:
            user = User.objects.get(muid=muid)
        except User.DoesNotExist:
            return CustomResponse(
                response="The user does not exist"
            ).get_failure_response()

        try:
            settings = UserSettings.objects.get(user=user)
        except UserSettings.DoesNotExist:
            return CustomResponse(
                response="The user settings don't exist"
            ).get_failure_response()

        serializer = UserTermSerializer(
            settings, data={"is_userterms_approved": True}, partial=True
        )
        if serializer.is_valid():
            settings = serializer.save()
            if settings.is_userterms_approved:
                response_data = {
                    "message": "User terms have been successfully approved."
                }
                return CustomResponse(response=response_data).get_success_response()
            else:
                response_data = {
                    "message": "The user terms have not been successfully approved."
                }
                return CustomResponse(response=response_data).get_failure_response()
        return CustomResponse(response="Invalid data provided").get_failure_response()

    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve Userterm.",
        responses={200: UserTermSerializer},
    )
    def get(self, request, muid):
        if denied := self._not_self(request, muid):
            return denied
        try:
            user = User.objects.get(muid=muid)
        except User.DoesNotExist:
            return CustomResponse(
                response="The user does not exist"
            ).get_failure_response()

        try:
            settings = UserSettings.objects.get(user=user)
        except UserSettings.DoesNotExist:
            return CustomResponse(
                response="The user settings don't exist"
            ).get_failure_response()

        if settings.is_userterms_approved:
            response_data = {"message": "User terms are approved."}
            return CustomResponse(response=response_data).get_success_response()
        else:
            response_data = {"message": "User terms are not approved."}
            return CustomResponse(response=response_data).get_failure_response()


@public_endpoint(reason="Public karma feed: last month's top user and college")
class KarmaFeedAPI(APIView):
    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve Karma Feed.",
        responses={200: inline_serializer("ProfileKarmaFeedResponse", fields={
            "top_user": inline_serializer("ProfileKarmaFeedTopUser", fields={
                "karma": s.IntegerField(),
                "full_name": s.CharField(allow_null=True),
                "muid": s.CharField(allow_null=True),
            }),
            "top_college": inline_serializer("ProfileKarmaFeedTopCollege", fields={
                "karma": s.IntegerField(),
                "name": s.CharField(allow_null=True),
            }),
        })},
    )
    def get(self, request):
        today = datetime.now().date()

        cache_key = f"karma_feed_{today}"
        cached_response = cache.get(cache_key)
        if cached_response:
            return CustomResponse(response=cached_response).get_success_response()

        first_day_of_last_month = (today.replace(day=1) - timedelta(days=1)).replace(
            day=1
        )
        last_day_of_last_month = today.replace(day=1) - timedelta(days=1)

        top_user = (
            KarmaActivityLog.objects.filter(
                appraiser_approved=True,
                created_at__date__range=(
                    first_day_of_last_month,
                    last_day_of_last_month,
                ),
            )
            .values("user_id", "user__full_name", "user__muid")
            .annotate(total_karma=Sum("karma"))
            .order_by("-total_karma")  # Sort by highest total_karma
            .first()  # Get the first entry (highest total_karma)
        )

        top_user = {
            "karma": top_user["total_karma"] if top_user else 0,
            "full_name": top_user["user__full_name"] if top_user else None,
            "muid": top_user["user__muid"] if top_user else None,
        }

        # Fetch the top college based on last month's karma
        top_org = (
            KarmaActivityLog.objects.select_related("user")
            .prefetch_related("user__user_organization_link_user__org")
            .filter(
                appraiser_approved=True,
                created_at__date__range=(
                    first_day_of_last_month,
                    last_day_of_last_month,
                ),
            )
            .values(
                "user__user_organization_link_user__org__id",
                "user__user_organization_link_user__org__title",
            )
            .annotate(total_karma=Sum("karma"))
            .order_by("-total_karma")  # Sort by highest total_karma
            .first()  # Get the first entry (highest total_karma)
        )

        top_college = {
            "karma": top_org["total_karma"] if top_org else 0,
            "name": (
                top_org["user__user_organization_link_user__org__title"]
                if top_org
                else None
            ),
        }

        response = {
            "top_user": top_user,
            "top_college": top_college,
        }
        try:
            midnight = now().replace(hour=23, minute=59, second=59)
            cache_timeout = (midnight - now()).seconds
            cache.set(cache_key, response, cache_timeout)
        except Exception as e:
            print(e)
            pass

        return CustomResponse(response=response).get_success_response()



class UserLevelFeedAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve User Level Feed.",
        responses={200: profile_serializer.UserLevelSerializer},
    )
    def get(self, request):
        if not JWTUtils.is_jwt_authenticated(request):
            return CustomResponse(general_message="Unauthorized").get_failure_response()
        user_id = JWTUtils.fetch_user_id(request)
        user_level = (
            UserLvlLink.objects.select_related("level")
            .filter(user_id=user_id)
            .values("level_id", "level__level_order", "level__name", "level__karma")
            .order_by("-created_at")
            .first()
        )
        if not user_level:
            # User has not been assigned a level yet (no UserLvlLink row).
            # Return neutral defaults instead of dereferencing None.
            return CustomResponse(
                response={
                    "level_order": 0,
                    "level_name": "",
                    "level_karma": 0,
                    "user_karma": 0,
                }
            ).get_success_response()
        # aggregate(), not annotate(): annotating each log row with Sum("karma")
        # groups by row, so .first() returned one row's karma instead of the
        # total earned at this level.
        user_karma = KarmaActivityLog.objects.filter(
            user_id=user_id,
            appraiser_approved=True,
            task__level_id=user_level.get("level_id"),
        ).aggregate(total_karma=Sum("karma"))
        return CustomResponse(
            response={
                "level_order": user_level.get("level__level_order"),
                "level_name": user_level.get("level__name"),
                "level_karma": user_level.get("level__karma"),
                "user_karma": user_karma.get("total_karma") or 0,
            }
        ).get_success_response()


class UserPreferencesAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Profile'], description="Retrieve User Preferences.",
        responses={200: inline_serializer("ProfileUserPreferencesResponse", fields={
            "domains": s.ListField(child=s.CharField()),
            "endgoals": s.ListField(child=s.CharField()),
            "orgs": s.ListField(child=inline_serializer("ProfileUserPreferencesOrg", fields={
                "id": s.CharField(allow_null=True),
                "name": s.CharField(allow_null=True),
            })),
        })},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        domains = UserDomains.objects.filter(user_id=user_id).values_list(
            "domain_name", flat=True
        )
        endgoals = UserEndgoals.objects.filter(user_id=user_id).values_list(
            "endgoal_name", flat=True
        )
        orgs = (
            UserOrganizationLink.objects.select_related("org")
            .filter(
                user_id=user_id,
                org__org_type__in=[
                    OrganizationType.COLLEGE.value,
                    OrganizationType.COMPANY.value,
                    OrganizationType.SCHOOL.value,
                ],
            )
            .values("org_id", "org__title")
        )
        return CustomResponse(
            response={
                "domains": domains,
                "endgoals": endgoals,
                "orgs": [
                    {"id": org.get("org_id"), "name": org.get("org__title")}
                    for org in orgs
                ],
            }
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Partially update User Preferences.",
        responses={200: OpenApiResponse(description="Success")},
    )
    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user_settings = UserSettings.objects.filter(user_id=user_id).first()

        if not user_settings:
            return CustomResponse(
                general_message="User settings not found"
            ).get_failure_response()

        serializer = profile_serializer.UserPreferencesSerializer(
            user_settings, data=request.data, partial=True
        )

        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                general_message="User settings updated successfully"
            ).get_success_response()

        return CustomResponse(response=serializer.errors).get_failure_response()

    
@public_endpoint(
    reason="Public profile summary by muid",
    review="returns name, college and domains of any muid without the is_public check",
)
class UserPermuteAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Profile'],
        description="Retrieve User Permute.",
        responses={200: profile_serializer.UserPermuteSerializer},
    )
    def get(self, request, muid):
        user = User.objects.prefetch_related("user_domains", "user_organization_link_user__org").filter(muid=muid).first()
        if user is None:
            return  CustomResponse(
                general_message="No user data available"
            ).get_failure_response()

        serializer = profile_serializer.UserPermuteSerializer(user, many=False)
        return CustomResponse(response=serializer.data).get_success_response()
