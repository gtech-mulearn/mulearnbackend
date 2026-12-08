from rest_framework import serializers
from django.db import transaction
from django.utils.timezone import now
from db.intern import InternTask
from db.user import User
from utils.intern_karma import intern_hashtag_error, revoke_intern_task_karma
from utils.intern_permissions import caller_team_id, current_membership, is_admin, team_ref, working_membership_error

class UserPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    def to_internal_value(self, data):
        # Try to retrieve user by muid first, then fallback to uuid (pk)
        user = User.objects.filter(muid=data).first()
        if user:
            return user
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            raise serializers.ValidationError(
                f"User with muid or user_id '{data}' does not exist."
            )

class ManageInternTaskSerializer(serializers.ModelSerializer):
    assigned_to = UserPrimaryKeyRelatedField(queryset=User.objects.all())
    # Accepted so older clients that still send it don't get "Unknown field.",
    # but always derived from the deadline in validate().
    iso_week = serializers.IntegerField(required=False)
    is_verified = serializers.BooleanField(required=False)
    complexity = serializers.ChoiceField(
        choices=['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'],
        default='LOW'
    )
    # #intern-{team code}-{slug}, for the assignee's team. Required on create.
    hashtag = serializers.CharField(max_length=75, required=False)
    assigned_to_name = serializers.SerializerMethodField()
    assigned_to_muid = serializers.SerializerMethodField()
    # The team the task was assigned in (null on tasks from before teams). Set from
    # the assignee's current team; not accepted from the client.
    team = serializers.SerializerMethodField()

    class Meta:
        model = InternTask
        fields = [
            'id', 'title', 'description', 'category', 'hashtag', 'complexity',
            'assigned_to', 'assigned_to_name', 'assigned_to_muid',
            'status', 'remark', 'team', 'deadline', 'iso_week', 'output_link',
            'karma_awarded', 'is_verified', 'verified_by_id', 'created_at'
        ]
        # karma_awarded is set only by the verify endpoint (and reset when verification is
        # revoked), so it can't be written through create or update.
        read_only_fields = ['created_at', 'verified_by_id', 'karma_awarded']

    def get_assigned_to_name(self, obj):
        return obj.assigned_to.full_name if obj.assigned_to else None

    def get_assigned_to_muid(self, obj):
        return obj.assigned_to.muid if obj.assigned_to else None

    def get_team(self, obj):
        return team_ref(obj.team)

    def validate(self, attrs):
        # The assignee must be a current member who isn't INACTIVE; a Lead may only
        # assign to members of their own team. The task belongs to the assignee's
        # current team. Re-checked only when the assignee changes on an update.
        assigned_to = attrs.get('assigned_to')
        team = self.instance.team if self.instance else None
        team_changed = False
        if assigned_to and (not self.instance or assigned_to.id != self.instance.assigned_to_id):
            link = current_membership(assigned_to.id)
            if working_membership_error(link):
                # Not a member, INACTIVE, not started yet or tenure ended.
                raise serializers.ValidationError(
                    {"assigned_to": f"User '{assigned_to.muid}' is not an active intern."}
                )
            request = self.context.get('request')
            if request is not None and not is_admin(request) and link.team_id != caller_team_id(request):
                raise serializers.ValidationError(
                    {"assigned_to": "You can only assign tasks to members of your own team."}
                )
            attrs['team_id'] = link.team_id
            team_changed = team is None or team.id != link.team_id
            team = link.team

        self._validate_hashtag(attrs, team, team_changed)

        # Prevent creating tasks with a past deadline (only on create, not update)
        if not self.instance and 'deadline' in attrs:
            if attrs['deadline'] < now().date():
                raise serializers.ValidationError(
                    {"deadline": "Task deadline cannot be in the past."}
                )

        # iso_week is always the deadline's ISO week; a client-sent value is ignored.
        # The timesheet prefill matches tasks on iso_week plus the deadline's ISO
        # year (there is no year column), so the two must never disagree.
        attrs.pop('iso_week', None)
        if 'deadline' in attrs:
            attrs['iso_week'] = attrs['deadline'].isocalendar()[1]

        # Block direct verification via PATCH — must use the /verify/ endpoint
        if attrs.get('is_verified') is True:
            raise serializers.ValidationError(
                "Task verification must be done via the dedicated verification endpoint."
            )

        return attrs

    def _validate_hashtag(self, attrs, team, team_changed):
        """
        The hashtag must start with #intern-{team code}- of the task's team. Required
        on create; on update it is re-checked when it is sent or the task moves to
        another team. It can't change while the task is verified (its karma log
        carries it). Tasks from before hashtags may keep none.
        """
        if 'hashtag' in attrs:
            attrs['hashtag'] = attrs['hashtag'].strip().lower()
        hashtag = attrs.get('hashtag', self.instance.hashtag if self.instance else None)

        if not self.instance and not hashtag:
            raise serializers.ValidationError({"hashtag": "This field is required."})
        if (
            self.instance and self.instance.is_verified
            and 'hashtag' in attrs and hashtag != self.instance.hashtag
        ):
            raise serializers.ValidationError(
                {"hashtag": "A verified task's hashtag can't be changed. Revoke verification first."}
            )
        if hashtag and ('hashtag' in attrs or team_changed):
            if team is None:
                raise serializers.ValidationError({"hashtag": "This task has no team, so it can't take a hashtag."})
            error = intern_hashtag_error(hashtag, team)
            if error:
                if team_changed and 'hashtag' not in attrs:
                    error = f"The task moves to team {team.code}, so it needs a new hashtag. {error}"
                raise serializers.ValidationError({"hashtag": error})

    def create(self, validated_data):
        user_id = self.context.get('user_id')
        validated_data['created_by_id'] = user_id
        validated_data['updated_by_id'] = user_id

        return super().create(validated_data)

    def update(self, instance, validated_data):
        user_id = self.context.get('user_id')
        validated_data['updated_by_id'] = user_id

        # Determine if we should revert verification:
        # Either admin explicitly sets is_verified=False, or changes the task status
        new_is_verified = validated_data.get('is_verified')
        new_status = validated_data.get('status')

        with transaction.atomic():
            # Lock the task and load it again, then apply this PATCH to the fresh
            # row: a verify that finished after `instance` was read keeps its
            # karma_awarded / verified_by, and can't slip past the revoke.
            locked = InternTask.objects.select_for_update().get(id=instance.id)
            for field in InternTask._meta.concrete_fields:
                setattr(instance, field.attname, getattr(locked, field.attname))

            # validate() checked this on the row it read; check it again on the
            # locked row in case the task was verified in between.
            if (
                locked.is_verified and 'hashtag' in validated_data
                and validated_data['hashtag'] != locked.hashtag
            ):
                raise serializers.ValidationError(
                    {"hashtag": "A verified task's hashtag can't be changed. Revoke verification first."}
                )

            should_revert = (
                locked.is_verified and (
                    new_is_verified is False or
                    (new_status is not None and new_status != locked.status)
                )
            )
            if should_revert:
                # Takes the karma back from the people it was given to (the user
                # on each intern karma log row), or removes the old
                # karma_activity_log row for tasks verified before that table.
                revoke_intern_task_karma(instance, user_id)
                validated_data['is_verified'] = False
                validated_data['verified_by_id'] = None
                validated_data['karma_awarded'] = 0

            return super().update(instance, validated_data)
