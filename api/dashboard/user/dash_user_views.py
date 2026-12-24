import uuid
from datetime import timedelta

from decouple import config as decouple_config
from django.contrib.auth.hashers import make_password
from django.core.files.storage import FileSystemStorage
from PIL import Image
from django.db import transaction
from django.db.models import Prefetch, Q
from rest_framework.views import APIView

from db.organization import UserOrganizationLink
from db.task import UserIgLink
from db.user import ForgotPassword, User, UserRoleLink
from utils.intern_permissions import deactivate_members, record_lead_removed
from utils.permission import (
    CustomizePermission,
    JWTUtils,
    includes_caller,
    invalidate_verified_roles,
    refuse_own_role_change,
    role_required,
    verified_role_required,
)
from utils.response import CustomResponse
from utils.exception import hidden_error
from utils.types import InternActorRole, OrganizationType, RoleType, WebHookActions, WebHookCategory
from utils.utils import CommonUtils, DateTimeUtils, DiscordWebhooks, send_template_mail
from . import dash_user_serializer
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from rest_framework import serializers as s
from utils.public_endpoint import public_endpoint
from utils.password_reset import (
    MAX_RESET_IDENTIFIER_LENGTH,
    RESET_SENT_MESSAGE,
    allow_reset_email,
    queue_reset_email,
)

BE_DOMAIN_NAME = decouple_config("BE_DOMAIN_NAME")


class UserInfoAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Info.",
        responses={200: dash_user_serializer.UserSerializer},
    )
    def get(self, request):
        user_muid = JWTUtils.fetch_muid(request)
        user = (
            User.objects.select_related("user_settings_user")
            .prefetch_related(
                "user_domains", "user_endgoals", "user_role_link_user__role"
            )
            .filter(muid=user_muid)
            .first()
        )
        if user is None:
            return CustomResponse(
                general_message="No user data available"
            ).get_failure_response()

        response = dash_user_serializer.UserSerializer(user, many=False).data

        return CustomResponse(response=response).get_success_response()


class UserGetPatchDeleteAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Get Patch Delete.",
        responses={200: dash_user_serializer.UserDetailsSerializer},
    )
    def get(self, request, user_id):
        user = User.objects.filter(id=user_id).first()

        if user is None:
            return CustomResponse(
                general_message="User Not Available"
            ).get_failure_response()

        serializer = dash_user_serializer.UserDetailsSerializer(user)

        return CustomResponse(response=serializer.data).get_success_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - User'], description="Delete User Get Patch Delete.",
        responses={200: dash_user_serializer.UserDetailsSerializer},
    )
    def delete(self, request, user_id):
        from django.db.models import ProtectedError
        from django.db import IntegrityError
        try:
            user = User.objects.get(id=user_id)
            user.delete()
            return CustomResponse(
                general_message="User deleted successfully"
            ).get_success_response()
        except User.DoesNotExist:
            return CustomResponse(general_message="User not found.").get_failure_response()
        except (ProtectedError, IntegrityError) as e:
            return CustomResponse(
                general_message="Cannot delete user as they are linked to other data."
            ).get_failure_response()
        except Exception:
            return CustomResponse(general_message=hidden_error("user_delete")).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - User'],
        description="Partially update User Get Patch Delete.",
        responses={200: dash_user_serializer.UserDetailsEditSerializer},
    )
    def patch(self, request, user_id):
        user = User.objects.get(id=user_id)

        request.data["admin"] = JWTUtils.fetch_user_id(request)

        serializer = dash_user_serializer.UserDetailsEditSerializer(
            user, data=request.data, partial=True
        )
        if serializer.is_valid():
            serializer.save()

            DiscordWebhooks.general_updates(
                WebHookCategory.USER.value, WebHookActions.UPDATE.value, user_id
            )

            return CustomResponse(
                general_message="User Edited Successfully",
                response=serializer.data,
            ).get_success_response()

        return CustomResponse(general_message=serializer.errors).get_failure_response()


class UserAPI(APIView):
    authentication_classes = [CustomizePermission]

    def normalize_list_param(self, values):
        """
        Supports:
        - repeated params: ?x=a&x=b
        - csv params: ?x=a,b
        - mixed: ?x=a&x=b,c
        """
        result = []
        for value in values:
            if value:
                result.extend(v.strip() for v in value.split(",") if v.strip())
        return result
    @role_required([RoleType.ADMIN.value])

    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User.",
        responses={200: dash_user_serializer.UserDashboardSerializer},
    )
    def get(self, request):
        user_queryset = User.objects.select_related(
            "wallet_user", "user_lvl_link_user", "user_lvl_link_user__level"
        ).all()

        # New Filters

        # karma filter
        minimum_karma = request.query_params.get("minKarma")
        if minimum_karma:
            try:
                minimum_karma = int(minimum_karma)
            except ValueError:
                return CustomResponse(
                    general_message="Invalid minKarma. It must be an integer."
                ).get_failure_response()

            user_queryset = user_queryset.filter(
                wallet_user__karma__gte=minimum_karma
            )

        # level filter
        level = request.query_params.get("level")
        if level:
            user_queryset = user_queryset.filter(
                user_lvl_link_user__level__name=level
            )

        # skill filter
        skills = self.normalize_list_param(request.query_params.getlist("skillIds"))
        if skills:
            user_queryset = user_queryset.filter(
                skill_progress__skill_id__in=skills
            ).distinct()
        
        # interest group filter
        interest_group_ids = self.normalize_list_param(request.query_params.getlist("interestGroupIds"))
        if interest_group_ids:
            user_queryset = user_queryset.filter(
                user_ig_link_user__ig_id__in=interest_group_ids
            ).distinct()

        # achievement filter
        achievement_ids = self.normalize_list_param(request.query_params.getlist("achievementIds"))
        if achievement_ids:
            user_queryset = user_queryset.filter(
                achievements__achievement_id__in=achievement_ids
            ).distinct()

        queryset = CommonUtils.get_paginated_queryset(
            user_queryset,
            request,
            [
                "muid",
                "full_name",
                "email",
                "mobile",
                "user_lvl_link_user__level__name",
            ],
            {
                "full_name": "full_name",
                "karma": "wallet_user__karma",
                "level": "user_lvl_link_user__level__name", 
                "created_at": "created_at",
            },
        )
        serializer = dash_user_serializer.UserDashboardSerializer(
            queryset.get("queryset"), many=True
        )

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=queryset.get("pagination")
        )


class UserManagementCSV(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Management C S V.",
        responses={200: dash_user_serializer.UserDashboardSerializer},
    )
    def get(self, request):
        user_queryset = User.objects.select_related(
            "wallet_user", "user_lvl_link_user", "user_lvl_link_user__level"
        ).all()

        serializer = dash_user_serializer.UserDashboardSerializer(
            user_queryset, many=True
        )

        return CommonUtils.generate_csv(serializer.data, "User")


class UserVerificationAPI(APIView):
    authentication_classes = [CustomizePermission]

    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Verification.",
        responses={200: dash_user_serializer.UserVerificationSerializer},
    )
    def get(self, request):
        user_queryset = UserRoleLink.objects.select_related(
            "user",
            "user__district",
            "user__district__zone",
            "user__district__zone__state",
            "user__district__zone__state__country",
            "role",
        ).prefetch_related(
            "user__user_organization_link_user__org",
            "user__user_organization_link_user__org__district",
            "user__user_organization_link_user__department",
            "user__user_ig_link_user__ig",
            "user__mentor_profile",
            "user__company_profile",
        ).filter(
            verified=False
        )

        # The unified page lists one role per tab (e.g. ?role=Enabler);
        # Mentor and Company requests are approved through their own flows.
        role = request.query_params.get("role")
        if role:
            user_queryset = user_queryset.filter(role__title=role)

        # Newest request first unless the client sorts; pk breaks ties so
        # offset pagination stays stable.
        user_queryset = user_queryset.order_by("-created_at", "pk")

        queryset = CommonUtils.get_paginated_queryset(
            user_queryset,
            request,
            search_fields=[
                "user__full_name",
                "user__mobile",
                "user__email",
                "user__muid",
                "role__title",
            ],
            sort_fields={
                "full_name": "user__full_name",
                "role_title": "role__title",
                "muid": "user__muid",
                "email": "user__email",
                "mobile": "user__mobile",
                "created_at": "created_at",
            },
        )
        serializer = dash_user_serializer.UserVerificationSerializer(
            queryset.get("queryset"), many=True
        )

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=queryset.get("pagination")
        )

    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - User'],
        description="Partially update User Verification.",
        responses={200: dash_user_serializer.UserVerificationSerializer},
    )
    def patch(self, request, link_id):
        user = UserRoleLink.objects.get(id=link_id)
        if includes_caller(request, [user.user_id]):
            return refuse_own_role_change()

        user_serializer = dash_user_serializer.UserVerificationSerializer(
            user, data=request.data, partial=True
        )

        if not user_serializer.is_valid():
            return CustomResponse(
                general_message=user_serializer.errors
            ).get_failure_response()

        user_serializer.save()
        invalidate_verified_roles(user.user_id)
        user_data = user_serializer.data

        DiscordWebhooks.general_updates(
            WebHookCategory.USER_ROLE.value,
            WebHookActions.UPDATE.value,
            user_data["user_id"],
        )

        send_template_mail(
            context=user_data,
            subject="Role request at μLearn!",
            address=["mentor_verification.html"],
        )

        return CustomResponse(
            response={"user_role_link": user_data}
        ).get_success_response()

    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - User'], description="Delete User Verification.",
        responses={200: dash_user_serializer.UserVerificationSerializer},
    )
    def delete(self, request, link_id):
        link = UserRoleLink.objects.select_related("role").get(id=link_id)
        if includes_caller(request, [link.user_id]):
            return refuse_own_role_change()
        title = link.role.title
        with transaction.atomic():
            link.delete()
            # An intern role taken away here must move the team membership too.
            if title == RoleType.INTERN.value:
                deactivate_members(
                    [link.user_id], JWTUtils.fetch_user_id(request), role=InternActorRole.ADMIN.value
                )
            elif title == RoleType.INTERN_LEAD.value:
                record_lead_removed(
                    [link.user_id], JWTUtils.fetch_user_id(request), role=InternActorRole.ADMIN.value
                )

        invalidate_verified_roles(link.user_id)
        return CustomResponse(
            general_message="Link deleted successfully"
        ).get_success_response()


class UserVerificationCSV(APIView):
    authentication_classes = [CustomizePermission]

    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Verification C S V.",
        responses={200: dash_user_serializer.UserVerificationSerializer},
    )
    def get(self, request):
        user_queryset = UserRoleLink.objects.select_related(
            "user",
            "user__district",
            "user__district__zone",
            "user__district__zone__state",
            "user__district__zone__state__country",
            "role",
        ).prefetch_related(
            "user__user_organization_link_user__org",
            "user__user_organization_link_user__org__district",
            "user__user_organization_link_user__department",
            "user__user_ig_link_user__ig",
            "user__mentor_profile",
            "user__company_profile",
        ).filter(
            verified=False
        )

        role = request.query_params.get("role")
        if role:
            user_queryset = user_queryset.filter(role__title=role)

        serializer = dash_user_serializer.UserVerificationSerializer(
            user_queryset, many=True
        )
        return CommonUtils.generate_csv(serializer.data, "User")


@public_endpoint(
    reason="Password reset request: the user is logged out",
    review="H4: no per-IP throttle yet (P1.5)",
)
class ForgotPasswordAPI(APIView):
    """Start a password reset.

    The answer is the same for every outcome (account found, not found,
    suspended, capped, mail queue down), so it cannot be used to find out
    who has an account (audit H4, P1.6). The mail goes through Celery after
    the commit, so a real account is not slower to answer either.
    """

    @extend_schema(tags=['Dashboard - User'], description="Create Forgot Password.",
        responses={200: OpenApiResponse(description="Same answer whether or not the account exists")},
    )
    def post(self, request):
        email_muid = request.data.get("emailOrMuid")
        if isinstance(email_muid, str):
            email_muid = email_muid.strip()
        if (
            not isinstance(email_muid, str)
            or not email_muid
            or len(email_muid) > MAX_RESET_IDENTIFIER_LENGTH
        ):
            return CustomResponse(
                general_message="emailOrMuid is required"
            ).get_failure_response()

        user = User.objects.filter(
            Q(muid=email_muid) | Q(email=email_muid)
        ).first()

        if user and user.email and allow_reset_email("main", user.id):
            created_at = DateTimeUtils.get_current_utc_time()
            expiry = created_at + timedelta(seconds=900)  # 15 minutes
            forget_user = ForgotPassword.objects.create(
                id=uuid.uuid4(), user=user, expiry=expiry, created_at=created_at
            )
            queue_reset_email(
                {"email": user.email, "token": forget_user.id},
                "Password Reset Requested",
                ["forgot_password.html"],
                kind="main",
                account_id=user.id,
            )

        return CustomResponse(
            general_message=RESET_SENT_MESSAGE
        ).get_success_response()


@public_endpoint(reason="Password reset: check the emailed token")
class ResetPasswordVerifyTokenAPI(APIView):
    @extend_schema(tags=['Dashboard - User'], description="Create Reset Password Verify Token.",
        responses={200: inline_serializer(
            name='UserResetPasswordVerifyTokenResponse',
            fields={'muid': s.CharField()},
        )},
    )
    def post(self, request, token):
        if not (forget_user := ForgotPassword.objects.filter(id=token).first()):
            return CustomResponse(
                general_message="Invalid Token"
            ).get_failure_response()

        current_time = DateTimeUtils.get_current_utc_time()

        if forget_user.expiry > current_time:
            muid = forget_user.user.muid
            return CustomResponse(response={"muid": muid}).get_success_response()
        else:
            forget_user.delete()
            return CustomResponse(
                general_message="Link is expired"
            ).get_failure_response()


@public_endpoint(
    reason="Password reset: set the password with the emailed token",
    review="M15: reset token stored in plain text, older tokens stay valid",
)
class ResetPasswordConfirmAPI(APIView):
    @extend_schema(tags=['Dashboard - User'], description="Create Reset Password Confirm.",
        responses={200: OpenApiResponse(description="Password reset confirmation")},
    )
    def post(self, request, token):
        if not (forget_user := ForgotPassword.objects.filter(id=token).first()):
            return CustomResponse(
                general_message="Invalid Token"
            ).get_failure_response()

        current_time = DateTimeUtils.get_current_utc_time()
        if forget_user.expiry > current_time:
            return self.save_password(request, forget_user)

        forget_user.delete()

        return CustomResponse(general_message="Link is expired").get_failure_response()

    def save_password(self, request, forget_user):
        new_password = request.data.get("password")
        hashed_pwd = make_password(new_password)

        forget_user.user.password = hashed_pwd
        forget_user.user.save()
        forget_user.delete()

        return CustomResponse(
            general_message="New Password Saved Successfully"
        ).get_success_response()


def _is_image(upload) -> bool:
    """True when Pillow can read the upload as an image. Leaves the file at 0."""
    try:
        with Image.open(upload) as img:
            img.verify()
        return True
    except Exception:
        return False
    finally:
        upload.seek(0)


class UserProfilePictureView(APIView):
    permission_classes = [CustomizePermission]

    # def get(self, request, user_id):
    #     user = User.objects.filter(id=user_id).first()

    #     if user is None:
    #         return CustomResponse(
    #             general_message="No user data available"
    #         ).get_failure_response()
    #     image_path = f'user/profile/{user_id}.png'
    #     response = ImageResponse(path=image_path)
    #     if response.exists():
    #         return response.get_success_response()
    #     else:
    #         return CustomResponse(
    #             general_message="No Profile picture available"
    #         ).get_failure_response()

    @extend_schema(tags=['Dashboard - User'], description="Partially update User Profile Picture.",
        responses={200: dash_user_serializer.UserSerializer},
    )
    def patch(self, request):
        DiscordWebhooks.general_updates(
            WebHookCategory.USER_PROFILE.value,
            WebHookActions.UPDATE.value,
            JWTUtils.fetch_user_id(request),
        )
        return CustomResponse(
            general_message="Successfully updated"
        ).get_success_response()

    @extend_schema(tags=['Dashboard - User'], description="Create User Profile Picture.",
        responses={200: dash_user_serializer.UserSerializer},
    )
    def post(self, request):
        # Security audit (H10): the user always comes from the token. A
        # `user_id` in the body is ignored, so nobody can replace another
        # user's picture.
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()

        if user is None:
            return CustomResponse(
                general_message="No user data available"
            ).get_failure_response()

        pic = request.FILES.get("profile")

        if pic is None:
            return CustomResponse(
                general_message="No profile picture"
            ).get_failure_response()

        # The client sets content_type, so also check the bytes are an image.
        if not pic.content_type.startswith("image/") or not _is_image(pic):
            return CustomResponse(
                general_message="Expected an image"
            ).get_failure_response()

        extention = ".png"  # os.path.splitext(pic.name)[1]
        fs = FileSystemStorage()
        filename = f"user/profile/{user_id}{extention}"
        if fs.exists(filename):
            fs.delete(filename)
        filename = fs.save(filename, pic)
        file_url = fs.url(filename)
        uploaded_file_url = f"{BE_DOMAIN_NAME}{file_url}"

        return CustomResponse(
            response={"user_id": user.id, "profile_pic": uploaded_file_url}
        ).get_success_response()


class UserAddOrgAPI(APIView):
    @extend_schema(
        tags=['Dashboard - User'],
        description="Create User Add Org.",
        request=dash_user_serializer.UserOrgLinkSerializer,
        responses={200: dash_user_serializer.UserOrgLinkSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        user = User.objects.filter(id=user_id).first()
        if user is None:
            return CustomResponse(
                general_message="No user data available"
            ).get_failure_response()
        serializer = dash_user_serializer.UserOrgLinkSerializer(
            data=request.data, context={"user": user}
        )
        if serializer.is_valid():
            org_link = serializer.save()
            if not org_link or isinstance(org_link, str):
                return CustomResponse(
                    general_message="organisation linked successfully"
                ).get_success_response()

            return CustomResponse(
                general_message="organisation linked successfully",
                response={
                    "organization_link": dash_user_serializer.GetUserLinkSerializer(
                        org_link
                    ).data,
                },
            ).get_success_response()
        return CustomResponse(response=serializer.errors).get_failure_response()

    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Add Org.",
        responses={200: dash_user_serializer.GetUserLinkSerializer},
    )
    def get(self, request):
        user = User.objects.filter(id=JWTUtils.fetch_user_id(request)).first()
        if user is None:
            return CustomResponse(
                general_message="No user data available"
            ).get_failure_response()

        links = UserOrganizationLink.objects.filter(
            user=user, org__org_type=OrganizationType.COLLEGE.value
        ).order_by("-created_at", "-id").select_related("org", "department")[:1]
        serializer = dash_user_serializer.GetUserLinkSerializer(
            instance=links, many=True
        )
        return CustomResponse(response=serializer.data).get_success_response()


@public_endpoint(
    reason="User search used by public pages",
    review="M11: anyone can list every user (id, name, muid, karma, orgs, IGs)",
)
class UserSearchAPI(APIView):
    @extend_schema(
        tags=['Dashboard - User'],
        description="Retrieve User Search.",
        responses={200: dash_user_serializer.UserBasicDetailsSerializer},
    )
    def get(self, request):
        role = request.query_params.get("role")
        ig_id = request.query_params.get("ig_id")
        org_id = request.query_params.get("org_id")

        queryset = (
            User.objects.all()
            .select_related("wallet_user")
            .prefetch_related(
                "user_settings_user",
                Prefetch(
                    "user_ig_link_user",
                    queryset=UserIgLink.objects.select_related("ig").only(
                        "user_id", "ig__id", "ig__name"
                    ),
                ),
                Prefetch(
                    "user_organization_link_user",
                    queryset=UserOrganizationLink.objects.select_related("org").only(
                        "user_id", "org__id", "org__title", "org__code", "org__org_type"
                    ),
                ),
            )
            .order_by("-wallet_user__karma")
        )
        if role:
            queryset = queryset.filter(
                user_role_link_user__role__title=role,
                user_role_link_user__verified=True,
            )
        if ig_id:
            queryset = queryset.filter(user_ig_link_user__ig_id=ig_id)

        if org_id:
            queryset = queryset.filter(user_organization_link_user__org_id=org_id)

        queryset = CommonUtils.get_paginated_queryset(
            queryset,
            request,
            search_fields=[
                "full_name",
                "muid",
            ],
        )
        serializer = dash_user_serializer.UserBasicDetailsSerializer(
            queryset.get("queryset"), many=True
        )

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=queryset.get("pagination")
        )


class UserPreferencesAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - User'], description="Retrieve User Preferences.",
        responses={200: dash_user_serializer.UserSerializer},
    )
    def get(self, request):
        user = User.objects.get(id=JWTUtils.fetch_user_id(request))

        response = {
            "interested_in_work": user.interested_in_work,
            "interested_in_gig_work": user.interested_in_gig_work,
        }

        return CustomResponse(response=response).get_success_response()

    @extend_schema(tags=['Dashboard - User'], description="Partially update User Preferences.",
        responses={200: dash_user_serializer.UserSerializer},
    )
    def patch(self, request):
        user = User.objects.get(id=JWTUtils.fetch_user_id(request))

        interested_in_work = request.data.get("interested_in_work")
        interested_in_gig_work = request.data.get("interested_in_gig_work")

        if isinstance(interested_in_work, bool):
            user.interested_in_work = interested_in_work
        if isinstance(interested_in_gig_work, bool):
            user.interested_in_gig_work = interested_in_gig_work

        user.save()

        return CustomResponse(
            general_message="Preferences updated successfully"
        ).get_success_response()


class UnverifiedOrgLinkUsersAPI(APIView):
    """List users with unverified org links and update their verification status.

    GET /api/v1/dashboard/user/unverified-org-links/
    PATCH /api/v1/dashboard/user/unverified-org-links/<link_id>/

    Access rules:
    - Admins:        see and update all unverified links platform-wide.
    - Campus Leads:  see and update only unverified links for their verified campus.

    Query params for GET (all optional):
        search    – matches full_name, muid, email, mobile, org title
        sortBy    – full_name | muid | email | org_title | created_at
        sortOrder – asc | desc
        page / perPage – pagination
    """

    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.CAMPUS_LEAD.value])
    @extend_schema(
        tags=["Dashboard - User"],
        description=(
            "Returns a paginated list of users whose UserOrganizationLink is not yet "
            "verified. Admins see all records; Campus Leads see only their own campus."
        ),
        responses={
            200: inline_serializer(
                name="UnverifiedOrgLinkUsersPaginatedResponse",
                fields={
                    "hasError": s.BooleanField(),
                    "statusCode": s.IntegerField(),
                    "message": s.DictField(),
                    "response": inline_serializer(
                        name="UnverifiedOrgLinkUsersPaginatedData",
                        fields={
                            "data": dash_user_serializer.UnverifiedOrgLinkUsersSerializer(many=True),
                            "pagination": inline_serializer(
                                name="UnverifiedOrgLinkPaginationInfo",
                                fields={
                                    "count": s.IntegerField(),
                                    "totalPages": s.IntegerField(),
                                    "isNext": s.BooleanField(),
                                    "isPrev": s.BooleanField(),
                                    "nextPage": s.IntegerField(allow_null=True),
                                },
                            ),
                        },
                    ),
                },
            )
        },
    )
    def get(self, request):
        from api.dashboard.campus.dash_campus_helper import get_user_college_link

        user_id = JWTUtils.fetch_user_id(request)
        roles = JWTUtils.fetch_role(request)

        base_qs = (
            UserOrganizationLink.objects.select_related(
                "user",
                "org",
            )
            .filter(verified=False)
            .only(
                "id", "graduation_year", "is_alumni", "created_at", "verified",
                "user__id", "user__full_name", "user__muid",
                "user__email", "user__mobile", "user__created_at",
                "org__id", "org__title", "org__org_type",
            )
        )

        if RoleType.ADMIN.value in roles:
            # Admins see everything
            queryset = base_qs
        else:
            # Campus Lead — resolve caller's verified campus
            user_org_link = get_user_college_link(user_id)
            if not user_org_link or not user_org_link.verified or user_org_link.org is None:
                return CustomResponse(
                    general_message="You do not have a verified campus organization."
                ).get_failure_response()
            queryset = base_qs.filter(org_id=user_org_link.org_id)

        paginated = CommonUtils.get_paginated_queryset(
            queryset,
            request,
            search_fields=[
                "user__full_name",
                "user__muid",
                "user__email",
                "user__mobile",
                "org__title",
            ],
            sort_fields={
                "full_name": "user__full_name",
                "muid": "user__muid",
                "email": "user__email",
                "org_title": "org__title",
                "created_at": "created_at",
            },
        )

        serializer = dash_user_serializer.UnverifiedOrgLinkUsersSerializer(
            paginated.get("queryset"), many=True
        )

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated.get("pagination")
        )

    @role_required([RoleType.ADMIN.value, RoleType.CAMPUS_LEAD.value])
    @extend_schema(
        tags=["Dashboard - User"],
        description=(
            "Update the verified field of a UserOrganizationLink. "
            "Admins can update any link; Campus Leads can only update links "
            "that belong to their own campus."
        ),
        request=inline_serializer(
            name="UnverifiedOrgLinkVerificationRequest",
            fields={"verified": s.BooleanField(required=True)},
        ),
        responses={
            200: dash_user_serializer.UnverifiedOrgLinkUsersSerializer,
        },
    )
    def patch(self, request, link_id):
        from api.dashboard.campus.dash_campus_helper import get_user_college_link

        link = UserOrganizationLink.objects.select_related(
            "user", "org"
        ).only(
            "id", "verified", "graduation_year", "is_alumni", "created_at", "org_id",
            "user__id", "user__full_name", "user__muid",
            "user__email", "user__mobile", "user__created_at",
            "org__id", "org__title", "org__org_type",
        ).filter(id=link_id).first()

        if link is None:
            return CustomResponse(
                general_message="Organization link not found."
            ).get_failure_response()

        roles = JWTUtils.fetch_role(request)

        if RoleType.ADMIN.value not in roles:
            # Campus Lead — resolve caller's verified campus
            user_id = JWTUtils.fetch_user_id(request)
            user_org_link = get_user_college_link(user_id)
            if not user_org_link or not user_org_link.verified or user_org_link.org is None:
                return CustomResponse(
                    general_message="You do not have a verified campus organization."
                ).get_failure_response()
            if link.org_id != user_org_link.org_id:
                return CustomResponse(
                    general_message="You can only manage links for your own campus."
                ).get_failure_response()

        verified = request.data.get("verified")
        if verified is None or not isinstance(verified, bool):
            return CustomResponse(
                general_message="Please provide a valid boolean 'verified' value in the request body."
            ).get_failure_response()

        # Update the verified flag idempotently
        link.verified = verified
        link.save(update_fields=["verified"])

        serializer = dash_user_serializer.UnverifiedOrgLinkUsersSerializer(link)
        return CustomResponse(
            general_message=f"Verification status set to {link.verified}.",
            response=serializer.data,
        ).get_success_response()
