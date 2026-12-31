from datetime import timedelta

from db.user import UserMentor

from django.db.models import Sum
from rest_framework import serializers

from db.organization import UserOrganizationLink
from db.task import KarmaActivityLog
from db.user import User
from utils.types import OrganizationType
from utils.utils import DateTimeUtils


class CampusDetailsSerializer(serializers.ModelSerializer):
    college_name = serializers.ReadOnlyField(source="org.title")
    campus_code = serializers.ReadOnlyField(source="org.code")
    campus_zone = serializers.ReadOnlyField(source="org.district.zone.name", allow_null=True)
    campus_lead = serializers.ReadOnlyField(source="user.full_name")
    total_karma = serializers.SerializerMethodField()
    total_members = serializers.SerializerMethodField()
    active_members = serializers.SerializerMethodField()
    rank = serializers.SerializerMethodField()

    class Meta:
        model = UserOrganizationLink
        fields = [
            "college_name",
            "campus_lead",
            "campus_code",
            "campus_zone",
            "total_karma",
            "total_members",
            "active_members",
            "rank",
        ]

    def get_total_members(self, obj):
        return obj.org.user_organization_link_org.count()

    def get_active_members(self, obj):
        last_month = DateTimeUtils.get_current_utc_time() - timedelta(days=30)
        return obj.org.user_organization_link_org.filter(
            verified=True,
            user__wallet_user__isnull=False,
            user__wallet_user__created_at__gte=last_month,
        ).count()

    def get_total_karma(self, obj):
        return (
            obj.org.user_organization_link_org.filter(
                org__org_type=OrganizationType.COLLEGE.value,
                verified=True,
                user__wallet_user__isnull=False,
            ).aggregate(total_karma=Sum("user__wallet_user__karma"))["total_karma"]
            or 0
        )

    def get_rank(self, obj):
        org_karma_dict = (
            UserOrganizationLink.objects.all()
            .values("org")
            .annotate(total_karma=Sum("user__wallet_user__karma"))
        )

        rank_dict = {
            data["org"]: data["total_karma"] if data["total_karma"] is not None else 0
            for data in org_karma_dict
        }

        sorted_rank_dict = dict(
            sorted(rank_dict.items(), key=lambda x: x[1], reverse=True)
        )

        if obj.org.id in sorted_rank_dict:
            keys_list = list(sorted_rank_dict.keys())
            position = keys_list.index(obj.org.id)
            return position + 1


class StudentLeaderboardSerializer(serializers.ModelSerializer):
    institution = serializers.SerializerMethodField()
    total_karma = serializers.IntegerField(source="wallet_user.karma", default=0)
    full_name = serializers.CharField()
    profile_pic = serializers.SerializerMethodField()

    def get_institution(self, user):
        return user.colleges[0].org.title if user.colleges else None

    def get_profile_pic(self, user):
        return str(user.profile_pic) if user.profile_pic else None

    class Meta:
        model = User
        fields = ["muid", "full_name", "total_karma", "institution", "profile_pic"]

class CampusScoreLeaderboardSerializer(serializers.Serializer):
    """One row of the Campus Score board (API schema)."""
    rank = serializers.IntegerField()
    id = serializers.CharField()
    code = serializers.CharField()
    title = serializers.CharField()
    student_karma = serializers.IntegerField()
    karma_score = serializers.FloatField()
    lc_count = serializers.IntegerField()
    mument_count = serializers.IntegerField()
    ip_count = serializers.IntegerField()
    cvp_count = serializers.IntegerField()
    campus_points = serializers.IntegerField()
    total_score = serializers.FloatField()


class WadhwaniCollegeLeaderboardSerializer(serializers.Serializer):
    code = serializers.CharField()
    title = serializers.CharField()
    total_karma = serializers.IntegerField()
    students = serializers.IntegerField()

class WadhwaniZoneLeaderboardSerializer(serializers.Serializer):
    zone_name = serializers.CharField()
    total_karma = serializers.IntegerField()
    students = serializers.IntegerField()


class IGMentorLeaderboardSerializer(serializers.Serializer):
    mentor_id = serializers.CharField(source='user.id')
    mentor_name = serializers.CharField(source='user.full_name')
    profile_pic = serializers.SerializerMethodField()
    ig_name = serializers.SerializerMethodField()
    total_karma = serializers.IntegerField()
    completed_sessions = serializers.IntegerField()
    rank = serializers.SerializerMethodField()

    def get_profile_pic(self, obj):
        return str(obj.user.profile_pic) if obj.user.profile_pic else None

    def get_ig_name(self, obj):
        ig = self.context.get('ig')
        return ig.name if ig else None

    def get_rank(self, obj):
        return self.context.get('rankings', {}).get(obj.user_id, None)


class CampusMentorLeaderboardSerializer(serializers.Serializer):
    mentor_id = serializers.CharField(source='user.id')
    mentor_name = serializers.CharField(source='user.full_name')
    profile_pic = serializers.SerializerMethodField()
    campus_name = serializers.SerializerMethodField()
    total_karma = serializers.IntegerField()
    completed_sessions = serializers.IntegerField()
    rank = serializers.SerializerMethodField()

    def get_profile_pic(self, obj):
        return str(obj.user.profile_pic) if obj.user.profile_pic else None

    def get_campus_name(self, obj):
        campus = self.context.get('campus')
        return campus.title if campus else None

    def get_rank(self, obj):
        return self.context.get('rankings', {}).get(obj.user_id, None)


class CompanyMentorLeaderboardSerializer(serializers.Serializer):
    mentor_id = serializers.CharField(source='user.id')
    mentor_name = serializers.CharField(source='user.full_name')
    profile_pic = serializers.SerializerMethodField()
    company_name = serializers.SerializerMethodField()
    total_karma = serializers.IntegerField()
    completed_sessions = serializers.IntegerField()
    rank = serializers.SerializerMethodField()

    def get_profile_pic(self, obj):
        return str(obj.user.profile_pic) if obj.user.profile_pic else None

    def get_company_name(self, obj):
        company = self.context.get('company')
        return company.name if company else None

    def get_rank(self, obj):
        return self.context.get('rankings', {}).get(obj.user_id, None)
