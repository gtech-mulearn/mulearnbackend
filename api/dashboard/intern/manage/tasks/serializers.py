from rest_framework import serializers
from db.intern import InternTask
from db.user import User
from utils.intern_karma import intern_hashtag_error, revoke_intern_task_karma
from utils.intern_permissions import (
    caller_team_id, current_membership, is_admin, team_ref, user_ref, working_membership_error,
)
from utils.intern_task_complexity import LEVELS, ComplexityError, evaluate
from utils.intern_task_state import SUBMITTED_STATUSES, is_locked, is_submitted, recorded_submission_time
from utils.types import InternTaskStatus
from utils.utils import DateTimeUtils
from api.dashboard.intern.tasks.karma_fields import KARMA_FIELDS, TaskKarmaFields

ACCEPTANCE_CRITERIA_MAX_LENGTH = 5000
QUESTIONNAIRE_FIELDS = ('complexity', 'complexity_answers', 'complexity_override_reason')
# What the Lead set when verifying; cleared when the task goes back to be worked on.
REVIEW_FIELDS = ('late_reason_status', 'lead_suggested_rating', 'lead_comment', 'appraisal_status', 'appraisal_note')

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

class ManageInternTaskSerializer(TaskKarmaFields, serializers.ModelSerializer):
    assigned_to = UserPrimaryKeyRelatedField(queryset=User.objects.all())
    # Accepted so older clients that still send it don't get "Unknown field.",
    # but always derived from the deadline in validate().
    iso_week = serializers.IntegerField(required=False)
    is_verified = serializers.BooleanField(required=False)
    status = serializers.ChoiceField(choices=InternTaskStatus.get_all_values(), required=False)
    # The Lead's level. Left out, it is the level the questionnaire suggests.
    complexity = serializers.ChoiceField(choices=LEVELS, required=False)
    # {question key: points}, see tasks/questionnaire/. Required on create.
    complexity_answers = serializers.JSONField(required=False)
    complexity_override_reason = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    # "What does done look like?" Required on create.
    acceptance_criteria = serializers.CharField(required=False, max_length=ACCEPTANCE_CRITERIA_MAX_LENGTH)
    verified_by = serializers.SerializerMethodField()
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
            'karma_awarded', 'is_verified', 'verified_by_id', 'verified_by', 'created_at',
            'acceptance_criteria', 'complexity_answers', 'complexity_score', 'suggested_complexity',
            'complexity_override_reason', 'questionnaire_version',
            'submitted_at', 'original_deadline', 'late_reason', 'late_reason_status',
            'lead_suggested_rating', 'lead_comment', 'appraisal_status', 'appraisal_note',
            *KARMA_FIELDS,
        ]
        # karma_awarded is set only when an Appraiser approves the task. output_link is
        # the intern's proof of work. The rest is set by the submit, verify and
        # appraisal endpoints or worked out from the questionnaire.
        read_only_fields = [
            'created_at', 'verified_by_id', 'karma_awarded', 'output_link',
            'complexity_score', 'suggested_complexity', 'questionnaire_version',
            'submitted_at', 'original_deadline', 'late_reason', 'late_reason_status',
            'lead_suggested_rating', 'lead_comment', 'appraisal_status', 'appraisal_note',
        ]

    def get_assigned_to_name(self, obj):
        return obj.assigned_to.full_name if obj.assigned_to else None

    def get_assigned_to_muid(self, obj):
        return obj.assigned_to.muid if obj.assigned_to else None

    def get_team(self, obj):
        return team_ref(obj.team)

    def get_verified_by(self, obj):
        return user_ref(obj.verified_by)

    def validate(self, attrs):
        # The assignee must be a current member who isn't INACTIVE; a Lead may only
        # assign to members of their own team. The task belongs to the assignee's
        # current team. Re-checked only when the assignee changes on an update.
        self._validate_state(attrs)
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

        self._validate_deadline(attrs)
        self._validate_complexity(attrs)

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

    def _reassigning(self, attrs):
        assigned_to = attrs.get('assigned_to')
        return bool(self.instance and assigned_to and assigned_to.id != self.instance.assigned_to_id)

    def _changed(self, attrs, field):
        """True when the request changes `field`: forms resend values they didn't touch."""
        return field in attrs and attrs[field] != getattr(self.instance, field)

    def _validate_state(self, attrs):
        """What an update may change, given how far the task has got."""
        task = self.instance
        if not task:
            # The assignee starts it; a task can't be created as already handed in.
            if attrs.get('status') in SUBMITTED_STATUSES:
                raise serializers.ValidationError({"status": "Only the intern can submit a task."})
            return

        unverifying = task.is_verified and attrs.get('is_verified') is False
        status_changed = self._changed(attrs, 'status')

        if task.is_verified and task.appraisal_status:
            # Verified in the current flow: an Appraiser returns it, an Admin reverts it.
            if unverifying or status_changed:
                raise serializers.ValidationError({
                    "status": "This task is with the Appraiser. They can return it to you, "
                              "or an Admin can revert the appraisal."
                })
        elif status_changed and attrs['status'] in SUBMITTED_STATUSES:
            raise serializers.ValidationError({"status": "Only the intern can submit a task."})
        elif status_changed and is_submitted(task):
            raise serializers.ValidationError({"status": "Use 'send back' to return a submitted task to the intern."})

        if self._reassigning(attrs) and (is_submitted(task) or task.is_verified):
            raise serializers.ValidationError(
                {"assigned_to": "A submitted task can't be reassigned. Send it back to the intern first."}
            )
        if is_locked(task) and not self._reassigning(attrs):
            for field in ('deadline', 'acceptance_criteria', *QUESTIONNAIRE_FIELDS):
                if self._changed(attrs, field) and (attrs[field] or getattr(task, field)):
                    label = field.replace('_', ' ')
                    raise serializers.ValidationError({
                        field: f"The {label} can't change after the task was submitted."
                    })

    def _validate_deadline(self, attrs):
        """
        Never into the past. An existing deadline can only move while it hasn't passed:
        after that the intern gives a reason for the delay, which the Lead can accept.
        A task given to someone else needs a deadline they can still meet.
        """
        task, today = self.instance, DateTimeUtils.get_ist_today()
        passed = bool(task and task.deadline and task.deadline < today)
        reassigning = self._reassigning(attrs)
        if reassigning and passed and not self._changed(attrs, 'deadline'):
            raise serializers.ValidationError(
                {"deadline": "The deadline has passed. Set a new one for the new assignee."}
            )
        if 'deadline' not in attrs or (task and not self._changed(attrs, 'deadline')):
            return
        if passed and not reassigning:
            raise serializers.ValidationError({
                "deadline": "The deadline has passed, so it can't be moved. If the intern has a good "
                            "reason, accept it when you verify the task."
            })
        if attrs['deadline'] < today:
            raise serializers.ValidationError({"deadline": "Task deadline cannot be in the past."})
        if task and not reassigning and task.original_deadline is None:
            attrs['original_deadline'] = task.deadline

    def _validate_complexity(self, attrs):
        """
        Required on create. On an update the questionnaire is scored again when any of
        its fields change, using the stored answers for those not sent.
        """
        task = self.instance
        if not task and not attrs.get('acceptance_criteria'):
            raise serializers.ValidationError({"acceptance_criteria": "Describe what done looks like."})
        if task and not any(self._changed(attrs, field) for field in QUESTIONNAIRE_FIELDS):
            for field in QUESTIONNAIRE_FIELDS:
                attrs.pop(field, None)
            return

        def value(field):
            return attrs[field] if field in attrs else getattr(task, field, None)

        answers_changed = not task or self._changed(attrs, 'complexity_answers')
        # New answers without a level mean "use the new suggestion", not the old level.
        chosen = attrs.get('complexity') if answers_changed else value('complexity')
        try:
            attrs.update(evaluate(value('complexity_answers'), chosen, value('complexity_override_reason')))
        except ComplexityError as error:
            raise serializers.ValidationError({error.field: error.message})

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

        # A new assignee starts clean: the earlier person's progress (an OVERDUE status,
        # a link, a submission) isn't theirs. A status or remark the Lead changes in the
        # same request is kept.
        if self._reassigning(validated_data):
            if not self._changed(validated_data, 'status'):
                validated_data['status'] = InternTaskStatus.NOT_STARTED.value
            if not self._changed(validated_data, 'remark'):
                validated_data['remark'] = None
            validated_data.update(
                original_deadline=None, submitted_at=None, late_reason=None, output_link=None,
                **dict.fromkeys(REVIEW_FIELDS),
            )

        # Tasks verified in the old flow only (validate() refuses the others).
        # Determine if we should revert verification:
        # Either admin explicitly sets is_verified=False, or changes the task status
        new_is_verified = validated_data.get('is_verified')
        new_status = validated_data.get('status')

        should_revert = (
            instance.is_verified and (
                new_is_verified is False or
                (new_status is not None and new_status != instance.status)
            )
        )
        if should_revert:
            # Takes the karma back from the people it was given to (the user
            # on each intern karma log row), or removes the old
            # karma_activity_log row for tasks verified before that table.
            revoke_intern_task_karma(instance, user_id)
            # Lateness counts from the first submission, which the old flow only logged.
            if not instance.submitted_at and instance.status in SUBMITTED_STATUSES and not self._reassigning(validated_data):
                validated_data['submitted_at'] = recorded_submission_time(instance)
            validated_data['is_verified'] = False
            validated_data['verified_by_id'] = None
            validated_data['karma_awarded'] = 0

        return super().update(instance, validated_data)
