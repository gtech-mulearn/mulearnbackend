from rest_framework import serializers

from db.mentor import SystemActionLog
from db.skill import Skill
from db.task import InterestGroup, TaskList
from utils.types import InterestGroupStatus


class IGTaskSerializer(serializers.ModelSerializer):
    """Read serializer for IG Lead tasks, matching TaskList contract + audit/review metadata."""

    channel = serializers.SerializerMethodField()
    type = serializers.SerializerMethodField()
    level = serializers.SerializerMethodField()
    org = serializers.SerializerMethodField()
    ig = serializers.SerializerMethodField()
    ig_id = serializers.CharField(read_only=True)
    reviewed_by = serializers.SerializerMethodField()
    requested_by = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    updated_by = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()

    class Meta:
        model = TaskList
        fields = [
            "id",
            "hashtag",
            "discord_link",
            "title",
            "description",
            "karma",
            "channel",
            "type",
            "active",
            "variable_karma",
            "usage_count",
            "level",
            "org",
            "ig",
            "ig_id",
            "event",
            "bonus_karma",
            "bonus_time",
            "approval_status",
            "rejection_reason",
            "reviewed_by",
            "reviewed_at",
            "requested_by",
            "requested_at",
            "skills",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at",
        ]

    def get_channel(self, obj):
        return obj.channel.name if obj.channel_id and obj.channel else None

    def get_type(self, obj):
        return obj.type.title if obj.type_id and obj.type else None

    def get_level(self, obj):
        return obj.level.name if obj.level_id and obj.level else None

    def get_org(self, obj):
        return obj.org.title if obj.org_id and obj.org else None

    def get_ig(self, obj):
        return obj.ig.name if obj.ig_id and obj.ig else None

    def get_reviewed_by(self, obj):
        return obj.reviewed_by_admin.full_name if obj.reviewed_by_admin_id and obj.reviewed_by_admin else None

    def get_requested_by(self, obj):
        return obj.requested_by.full_name if obj.requested_by_id and obj.requested_by else None

    def get_created_by(self, obj):
        return obj.created_by.full_name if obj.created_by_id and obj.created_by else None

    def get_updated_by(self, obj):
        return obj.updated_by.full_name if obj.updated_by_id and obj.updated_by else None

    def get_skills(self, obj):
        return [
            {"id": str(link.skill.id), "name": link.skill.name, "code": link.skill.code}
            for link in obj.skill_links.all()
            if link.skill_id and link.skill
        ]


class _BaseIGTaskWriteSerializer(serializers.ModelSerializer):
    """
    Shared validation for IG Lead task creation and updates.
    Admin-only fields (`usage_count`, `variable_karma`, `bonus_karma`, `bonus_time`)
    and workflow fields (`active`, `approval_status`, review/audit columns) are
    excluded from writable fields and enforced server-side.
    """

    karma = serializers.IntegerField(min_value=1, max_value=2147483647, required=True)
    skill_ids = serializers.ListField(
        child=serializers.CharField(max_length=36),
        required=False,
        allow_empty=True,
        write_only=True,
    )

    class Meta:
        model = TaskList
        fields = (
            "hashtag",
            "discord_link",
            "title",
            "description",
            "karma",
            "channel",
            "type",
            "level",
            "ig",
            "skill_ids",
        )
        extra_kwargs = {
            "ig": {"required": True, "allow_null": False},
            "type": {"required": True, "allow_null": False},
            "title": {"required": True, "allow_blank": False},
            "hashtag": {"required": True, "allow_blank": False},
        }

    def validate_hashtag(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Hashtag cannot be empty.")
        qs = TaskList.objects.filter(hashtag__iexact=cleaned)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        existing = qs.values("is_deleted").first()
        if existing:
            if existing["is_deleted"]:
                raise serializers.ValidationError("This hashtag was used by a deleted task.")
            raise serializers.ValidationError("A task with this hashtag already exists.")
        return cleaned

    def validate_ig(self, value):
        if value.status != InterestGroupStatus.ACTIVE.value:
            raise serializers.ValidationError("Selected Interest Group is not active.")
        return value

    def validate_skill_ids(self, value):
        if not value:
            return []
        unique_ids = list(dict.fromkeys(str(sid).strip() for sid in value if str(sid).strip()))
        active_ids = set(
            Skill.objects.filter(id__in=unique_ids, is_active=True).values_list("id", flat=True)
        )
        invalid = [sid for sid in unique_ids if sid not in active_ids]
        if invalid:
            raise serializers.ValidationError(
                f"Invalid or inactive skill IDs: {', '.join(invalid)}"
            )
        return unique_ids


class IGTaskCreateSerializer(_BaseIGTaskWriteSerializer):
    """Create serializer for IG Lead tasks."""


class IGTaskUpdateSerializer(_BaseIGTaskWriteSerializer):
    """Update/resubmit serializer for IG Lead tasks (supports PUT and partial PATCH)."""

    karma = serializers.IntegerField(min_value=1, max_value=2147483647, required=False)


class IGTaskAuditLogSerializer(serializers.ModelSerializer):
    """Read serializer for task audit history entries stored in SystemActionLog."""

    actor = serializers.SerializerMethodField()

    class Meta:
        model = SystemActionLog
        fields = [
            "id",
            "action_type",
            "actor",
            "old_data",
            "new_data",
            "remarks",
            "created_at",
        ]

    def get_actor(self, obj):
        if not obj.actor_user_id or not obj.actor_user:
            return None
        return {
            "id": str(obj.actor_user_id),
            "full_name": obj.actor_user.full_name,
        }
