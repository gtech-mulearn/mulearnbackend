from rest_framework import serializers
from db.intern import InternTask
from utils.intern_permissions import team_ref
from .karma_fields import KARMA_FIELDS, TaskKarmaFields


class InternTaskSerializer(TaskKarmaFields, serializers.ModelSerializer):
    assigned_to_name = serializers.CharField(source='assigned_to.full_name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)
    # The team the task was assigned in (null on tasks from before teams).
    team = serializers.SerializerMethodField()

    class Meta:
        model = InternTask
        fields = [
            'id', 'title', 'description', 'category', 'hashtag', 'complexity',
            'assigned_to', 'assigned_to_name', 'status', 'deadline',
            'remark', 'team', 'karma_awarded', 'output_link', 'is_verified', 'verified_by',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
            'acceptance_criteria', 'submitted_at', 'late_reason', 'late_reason_status',
            'appraisal_status', *KARMA_FIELDS,
        ]
        read_only_fields = ['remark', 'hashtag']

    def get_team(self, obj):
        return team_ref(obj.team)
