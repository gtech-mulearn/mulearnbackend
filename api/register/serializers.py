import uuid
from django.contrib.auth.hashers import make_password
from django.db import transaction
from rest_framework import serializers

from api.integrations.kkem.kkem_helper import decrypt_kkem_data, send_data_to_kkem
from db.integrations import Integration, IntegrationAuthorization
from db.organization import (
    Country,
    Department,
    District,
    Organization,
    State,
    UnverifiedOrganization,
    UserOrganizationLink,
    Zone,
)
from db.task import (
    InterestGroup,
    Level,
    MucoinInviteLog,
    UserIgLink,
    UserLvlLink,
    Wallet,
)
from db.user import (
    MentorApplication,
    Role,
    Socials,
    User,
    UserMentor,
    UserReferralLink,
    UserRoleLink,
    UserSettings,
)
from utils.exception import CustomException, hidden_error
from utils.ig_members import invalidate_ig_list_cache
from utils.types import OrganizationType, RoleType
from utils.utils import DateTimeUtils, check_alumni_status
from . import register_helper


class LearningCircleUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "muid", "full_name", "email", "mobile"]


class BaseSerializer(serializers.Serializer):
    id = serializers.CharField()
    title = serializers.CharField()


class RoleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Role
        fields = ["id", "title"]


class CountrySerializer(serializers.ModelSerializer):
    class Meta:
        model = Country
        fields = ["id", "name"]


class StateSerializer(serializers.ModelSerializer):
    class Meta:
        model = State
        fields = ["id", "name"]


class DistrictSerializer(serializers.ModelSerializer):
    class Meta:
        model = District
        fields = ["id", "name"]


class OrgSerializer(serializers.ModelSerializer):
    class Meta:
        model = Organization
        fields = ["id", "title"]


class DepartmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Department
        fields = ["id", "title"]


class AreaOfInterestAPISerializer(serializers.ModelSerializer):
    class Meta:
        model = InterestGroup
        fields = ["id", "name"]


class UserDetailSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()

    def get_role(self, obj):
        role_link = obj.user_role_link_user.filter(
            role__title__in=[RoleType.MENTOR.value, RoleType.ENABLER.value]
        ).select_related("role").first()
        return role_link.role.title if role_link else None

    class Meta:
        model = User
        fields = [
            "id",
            "muid",
            "email",
            "role",
            "full_name",
        ]


class UserOrgLinkSerializer(serializers.ModelSerializer):
    user = serializers.CharField(required=False)
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.all(), required=False
    )
    graduation_year = serializers.CharField(required=False)
    organizations = serializers.PrimaryKeyRelatedField(
        queryset=Organization.objects.all(), many=True, required=True
    )

    def create(self, validated_data):
        department = validated_data.get("department", None)
        graduation_year = validated_data.get("graduation_year", None)

        is_college = lambda org: org.org_type == OrganizationType.COLLEGE.value

        UserOrganizationLink.objects.bulk_create(
            {
                UserOrganizationLink(
                    user=validated_data["user"],
                    org=org,
                    created_by=validated_data["user"],
                    created_at=DateTimeUtils.get_current_utc_time(),
                    verified=True,
                    department=department if is_college(org) else None,
                    graduation_year=graduation_year if is_college(org) else None,
                    is_alumni=check_alumni_status(graduation_year) if is_college(org) else False,
                )
                for org in validated_data["organizations"]
            }
        )

    class Meta:
        model = UserOrganizationLink
        fields = ["user", "organizations", "department", "graduation_year"]


class MentorSerializer(serializers.ModelSerializer):
    user = serializers.CharField(required=False)
    about = serializers.CharField(required=False)
    reason = serializers.CharField(required=False)
    hours = serializers.ChoiceField(choices=UserMentor.HoursCommitment.choices, required=False, allow_null=True)

    def create(self, validated_data):
        about = validated_data.get("about", None)
        reason = validated_data.get("reason", None)
        hours = validated_data.get("hours", None)

        # UserMentor is now a single profile row per user — get_or_create
        # rather than create, since a prior mentor application may already
        # have provisioned this user's profile row.
        UserMentor.objects.get_or_create(
            user=validated_data["user"],
            defaults={
                "about": about,
                "reason": reason,
                "hours": hours,
                "created_by": validated_data["user"],
                "created_at": DateTimeUtils.get_current_utc_time(),
                "updated_by": validated_data["user"],
                "updated_at": DateTimeUtils.get_current_utc_time(),
            },
        )

    class Meta:
        model = UserMentor
        fields = [
            "user",
            "about",
            "reason",
            "hours",
        ]


class ReferralSerializer(serializers.ModelSerializer):
    user = serializers.CharField(required=False)
    muid = serializers.CharField(required=False)
    invite_code = serializers.CharField(required=False)

    class Meta:
        model = UserReferralLink
        fields = ["muid", "user", "invite_code", "is_coin"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "muid" in data:
            data["muid"] = instance.get("muid").muid
        return data

    def validate(self, attrs):
        if not attrs.get("muid", None) and not attrs.get("invite_code", None):
            raise serializers.ValidationError(
                "Please provide either a referral μID or an invite code"
            )
        return super().validate(attrs)

    def validate_muid(self, muid):
        if referral := User.objects.filter(muid=muid).first():
            return referral

        raise serializers.ValidationError(
            "The provided referrer's μID is not valid. Please double-check and try again."
        )

    def validate_invite_code(self, invite_code):
        try:
            return MucoinInviteLog.objects.filter(invite_code=invite_code).first().user
        except MucoinInviteLog.DoesNotExist as e:
            raise serializers.ValidationError(
                "The provided invite code is not valid."
            ) from e

    def create(self, validated_data):
        referral = validated_data.get("invite_code", None) or validated_data.get(
            "muid", None
        )

        validated_data.update(
            {
                "created_by": validated_data["user"],
                "updated_by": validated_data["user"],
                "referral": referral,
                "is_coin": "invite_code" in validated_data,
            }
        )
        validated_data.pop("invite_code", None) or validated_data.pop("muid", None)
        return super().create(validated_data)


class IntegrationSerializer(serializers.Serializer):
    param = serializers.CharField()
    title = serializers.CharField()

    def validate_param(self, param):
        try:
            details = decrypt_kkem_data(param)
            jsid = details["jsid"][0]
            dwms_id = details["dwms_id"][0]

            if IntegrationAuthorization.objects.filter(integration_value=jsid).exists():
                raise CustomException(
                    "This KKEM account is already connected to another user"
                )

            return {"jsid": jsid, "dwms_id": dwms_id}
        except CustomException as e:
            raise serializers.ValidationError(str(e.detail)) from e
        except Exception as e:
            raise serializers.ValidationError(
                hidden_error("kkem_integration_param", "Invalid integration details.")
            ) from e

    def validate_title(self, integration):
        try:
            return Integration.objects.get(name=integration)
        except Integration.DoesNotExist as e:
            raise serializers.ValidationError("Unknown integration.") from e

    def create(self, validated_data):
        kkem_link = IntegrationAuthorization.objects.create(
            user=validated_data["user"],
            integration=validated_data["title"],
            integration_value=validated_data["param"]["jsid"],
            additional_field=validated_data["param"]["dwms_id"],
            verified=True,
        )

        send_data_to_kkem(kkem_link)
        return kkem_link


class UnverifiedOrganizationCreateSerializer(serializers.ModelSerializer):
    graduation_year = serializers.IntegerField(required=False, allow_null=True)
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.all(), required=False, allow_null=True
    )

    def create(self, validated_data):
        validated_data["created_by_id"] = self.context.get("user_id")
        return UnverifiedOrganization.objects.create(**validated_data)

    def validate_org_type(self, org_type):
        if org_type not in OrganizationType.get_all_values():
            raise serializers.ValidationError("Invalid organization type")
        return org_type

    class Meta:
        model = UnverifiedOrganization
        fields = ["title", "org_type", "graduation_year", "department"]


# Roles a user may pick for themselves at signup (security audit C1). Any other
# role id (Admin, Fellow, Campus Lead, IG Lead...) is rejected with a 400, so
# privileged roles can only be granted by an admin. Student and Mulearner are
# auto-verified below; the others stay unverified until approved.
SIGNUP_ROLE_TITLES = (
    RoleType.STUDENT.value,
    RoleType.MULEARNER.value,
    RoleType.MENTOR.value,
    RoleType.ENABLER.value,
    RoleType.COMPANY.value,
)

# Mentor types a user may pick for themselves at signup. Campus Mentor is left
# out on purpose: a Campus Lead nominates campus mentors (or an admin assigns
# them), nobody self-registers as one.
SIGNUP_MENTOR_TIERS = (
    MentorApplication.MentorTier.IG_MENTOR.value,
    MentorApplication.MentorTier.COMPANY_MENTOR.value,
)
CAMPUS_MENTOR_SELF_SERVICE_ERROR = (
    "Campus Mentor is assigned by your Campus Lead and can't be chosen here."
)


def fill_missing_preferred_mentor_tier(user, tier):
    """
    Store a signup mentor type for an existing user who has none yet.

    Used where signup skips the serializer (Google retry for an orphan user).
    Silently does nothing unless the tier is a self-service tier, the user
    holds the Mentor role and no tier is stored: a stored value is never
    overwritten. Returns True when a value was written.
    """
    if tier not in SIGNUP_MENTOR_TIERS:
        return False
    if not UserRoleLink.objects.filter(
        user=user, role__title=RoleType.MENTOR.value
    ).exists():
        return False
    return bool(
        UserSettings.objects.filter(
            user=user, preferred_mentor_tier__isnull=True
        ).update(preferred_mentor_tier=tier)
    )


class UserSerializer(serializers.ModelSerializer):
    role = serializers.PrimaryKeyRelatedField(
        queryset=Role.objects.filter(title__in=SIGNUP_ROLE_TITLES),
        required=False,
        write_only=True,
    )
    area_of_interest = serializers.PrimaryKeyRelatedField(
        queryset=InterestGroup.objects.all(), many=True, required=False
    )
    # Mentor type picked at signup. Stored on user_settings and returned by
    # /dashboard/user/info/ so the mentor application can reuse it.
    preferred_mentor_tier = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, write_only=True
    )

    def validate_role(self, role):
        # Second layer behind the filtered queryset: decide on the role's title,
        # so a privileged role is refused however it was looked up.
        if role is not None and role.title not in SIGNUP_ROLE_TITLES:
            raise serializers.ValidationError("This role can't be chosen at signup.")
        return role

    def validate_preferred_mentor_tier(self, tier):
        # Missing, null and "" all mean "not chosen".
        if not tier:
            return None
        if tier == MentorApplication.MentorTier.CAMPUS_MENTOR.value:
            raise serializers.ValidationError(CAMPUS_MENTOR_SELF_SERVICE_ERROR)
        if tier not in SIGNUP_MENTOR_TIERS:
            raise serializers.ValidationError(
                f'"{tier}" is not a valid choice. Use one of: {", ".join(SIGNUP_MENTOR_TIERS)}.'
            )
        return tier

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # A mentor type only makes sense for a Mentor signup. No role means
        # the default (Mulearner), so a tier without a role is refused too.
        role = attrs.get("role")
        if attrs.get("preferred_mentor_tier") and (
            role is None or role.title != RoleType.MENTOR.value
        ):
            raise serializers.ValidationError(
                {"preferred_mentor_tier": "Only mentors can choose a mentor type."}
            )
        return attrs

    def create(self, validated_data):
        role = validated_data.pop("role", None)
        area_of_interest = validated_data.pop("area_of_interest", None)
        preferred_mentor_tier = validated_data.pop("preferred_mentor_tier", None) or None

        validated_data["muid"] = register_helper.generate_muid(
            validated_data["full_name"]
        )

        password = validated_data.pop("password", None)
        validated_data["password"] = make_password(password) if password else None

        user = super().create(validated_data)

        additional_values = {"user": user, "created_by": user, "updated_by": user}

        Wallet.objects.create(**additional_values)
        Socials.objects.create(**additional_values)
        UserSettings.objects.create(
            preferred_mentor_tier=preferred_mentor_tier, **additional_values
        )

        if level := Level.objects.filter(level_order="1").first():
            UserLvlLink.objects.create(level=level, grit=100, **additional_values)

        additional_values.pop("updated_by")

        if not role:
            role = Role.objects.filter(title=RoleType.MULEARNER.value).first()

        if role:
            UserRoleLink.objects.create(
                role=role,
                verified=role.title in (
                    RoleType.STUDENT.value,
                    RoleType.MULEARNER.value,
                ),
                **additional_values,
            )

        if area_of_interest:
            UserIgLink.objects.bulk_create(
                {
                    UserIgLink(
                        user=user,
                        ig=ig,
                        created_by=user,
                        created_at=DateTimeUtils.get_current_utc_time(),
                    )
                    for ig in area_of_interest
                }
            )
            # bulk_create sends no post_save, so refresh the cached IG lists
            # (their member counts) here. If signup is rolled back later
            # (user.delete()), the post_delete receiver refreshes them again.
            invalidate_ig_list_cache()

        return user

    class Meta:
        model = User
        fields = [
            "full_name",
            "email",
            # "mobile",
            "password",
            "dob",
            "gender",
            "role",
            "district",
            "area_of_interest",
            "preferred_mentor_tier",
        ]
        extra_kwargs = {
            # Google sign-ups don't supply a password — must be optional here.
            "password": {"required": False, "allow_null": True},
        }


# class UserInterestSerializer(serializers.ModelSerializer):
#     id = serializers.CharField(read_only=True)
#     user = serializers.CharField(read_only=True)
#     choosen_interests = serializers.JSONField()
#     other_interests = serializers.JSONField(required=False)
#     choosen_endgoals = serializers.JSONField()
#     other_endgoals = serializers.JSONField(required=False)
#     created_at = serializers.DateTimeField(read_only=True)
#     updated_at = serializers.DateTimeField(read_only=True)

#     def create(self, validated_data):
#         validated_data["created_at"] = validated_data["updated_at"] = (
#             DateTimeUtils.get_current_utc_time()
#         )
#         if user := self.context.get("user"):
#             validated_data["user"] = user
#         else:
#             return serializers.ValidationError("User not found")
#         return super().create(validated_data)

#     def update(self, instance, validated_data):
#         if validated_data.get("choosen_interests", None):
#             instance.choosen_interests = validated_data.get("choosen_interests", [])
#         if validated_data.get("other_interests", None):
#             instance.other_interests = validated_data.get("other_interests", [])
#         if validated_data.get("choosen_endgoals", None):
#             instance.choosen_endgoals = validated_data.get("choosen_endgoals", [])
#         if validated_data.get("other_endgoals", None):
#             instance.other_endgoals = validated_data.get("other_endgoals", [])
#         instance.updated_at = DateTimeUtils.get_current_utc_time()
#         return instance.save()

#     def validate_choosen_interests(self, interests):
#         if not all(
#             interest in ("hardware", "coder", "creative", "manager", "others")
#             for interest in interests
#         ):
#             raise serializers.ValidationError("Invalid interests selected.")
#         return list(set(interests))

#     def validate_choosen_endgoals(self, end_goals):
#         if not all(
#             goal
#             in (
#                 "job",
#                 "higher_education",
#                 "gig_work",
#                 "entrepreneurship",
#                 "r&d",
#                 "others",
#             )
#             for goal in end_goals
#         ):
#             raise serializers.ValidationError("Invalid end goals selected.")
#         return list(set(end_goals))

#     class Meta:
#         model = UserInterests
#         fields = [
#             "id",
#             "user",
#             "choosen_interests",
#             "other_interests",
#             "choosen_endgoals",
#             "other_endgoals",
#             "created_at",
#             "updated_at",
#         ]


class RegisterSerializer(serializers.Serializer):
    user = UserSerializer()
    integration = IntegrationSerializer(required=False)
    referral = ReferralSerializer(required=False)

    def create(self, validated_data):
        with transaction.atomic():
            user = UserSerializer().create(validated_data.pop("user"))
            # UserInterestSerializer(context={"user": user}).create(
            #     validated_data.pop("interests")
            # )
            if integration := validated_data.pop("integration", None):
                integration.update({"user": user})
                IntegrationSerializer().create(integration)

            if referral := validated_data.pop("referral", None):
                referral.update({"user": user})
                ReferralSerializer().create(referral)
        return user

    class Meta:
        model = User
        fields = [
            "user",
            "interests",
            "integration",
            "referral",
        ]


class UserCountrySerializer(serializers.ModelSerializer):
    country_name = serializers.CharField(source="name")

    class Meta:
        model = Country
        fields = ["country_name"]


class UserStateSerializer(serializers.ModelSerializer):
    state_name = serializers.CharField(source="name")

    class Meta:
        model = State
        fields = ["state_name"]


class UserZoneSerializer(serializers.ModelSerializer):
    zone_name = serializers.CharField(source="name")

    class Meta:
        model = Zone
        fields = ["zone_name"]


class LocationSerializer(serializers.ModelSerializer):
    location = serializers.SerializerMethodField()

    class Meta:
        model = District
        fields = ("id", "location")

    def get_location(self, obj):
        return f"{obj.name}, {obj.zone.state.name}, {obj.zone.state.country.name}"
