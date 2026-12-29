"""Serializers for campus submissions.

Create and edit check formats (types, lengths, URLs, choices, MUIDs, ids
exist), that a linked meeting or event belongs to the campus, and that the
campus has no other submission for a chosen CVP task. Required fields and all
other rules are checked on submit (submit_checks.py).
Unknown keys are rejected by the strict-serializer patch in
mulearnbackend/__init__.py, so a key that doesn't belong to the submission
type returns 400.
"""
from django.core.validators import URLValidator
from django.db.models import Q, Sum
from rest_framework import serializers

from db.campus_submission import (
    CampusCvpTask,
    CampusPointsLedger,
    CampusProgram,
    CampusSubmission,
    CampusSubmissionIgLink,
    CampusSubmissionUserLink,
)
from db.events import Event
from db.impact_project import ImpactProject, ImpactProjectUserLink
from db.learning_circle import CircleMeetingLog
from db.task import InterestGroup
from db.user import User

from .. import queries

MAX_MEMBERS = 500
http_url = URLValidator(schemes=["http", "https"])
Type = CampusSubmission.SubmissionType
UserType = CampusSubmissionUserLink.UserType


def _check_ig(ig_id):
    if ig_id and not InterestGroup.objects.filter(id=ig_id).exists():
        raise serializers.ValidationError("Interest group not found.")
    return ig_id


# ── details, one serializer per type ─────────────────────────────────────────

class LcDetailsSerializer(serializers.Serializer):
    program_type = serializers.ChoiceField(choices=CampusProgram.ProgramType.choices)
    circle_meeting_id = serializers.CharField(max_length=36, required=False, allow_null=True)
    event_id = serializers.CharField(max_length=36, required=False, allow_null=True)
    # An LC has one IG; it's stored as a campus_submission_ig_link row.
    ig_id = serializers.CharField(max_length=36, required=False, allow_null=True)
    topic = serializers.CharField(max_length=200, required=False, allow_null=True, allow_blank=True)
    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)
    mode = serializers.ChoiceField(choices=CampusProgram.Mode.choices, required=False, allow_null=True)
    batch_department = serializers.CharField(max_length=150, required=False, allow_null=True, allow_blank=True)
    participant_count = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    proof_types = serializers.ListField(
        child=serializers.ChoiceField(choices=CampusProgram.ProofType.choices), required=False, allow_empty=True,
    )

    # Ownership is checked here too, not only on submit: a draft already claims
    # its meeting or event, and draft detail shows the linked record.
    def validate_circle_meeting_id(self, value):
        if value and not CircleMeetingLog.objects.filter(
            id=value, circle_id__org_id=self.context["org_id"],
        ).exists():
            raise serializers.ValidationError("Circle meeting not found for your campus.")
        return value

    def validate_event_id(self, value):
        org_id = self.context["org_id"]
        if value and not Event.objects.filter(
            Q(organiser_org_id=org_id) | Q(scope_org_id=org_id), id=value, deleted_at__isnull=True,
        ).exists():
            raise serializers.ValidationError("Event not found for your campus.")
        return value

    def validate_ig_id(self, value):
        return _check_ig(value)

    def validate_proof_types(self, value):
        return list(dict.fromkeys(value))  # drop repeats, keep order

    def validate(self, attrs):
        # Mirrors chk_campus_program_source, so the lead gets a 400, not a 500.
        # On edit, keys the request leaves out keep their stored value.
        effective = {**self.context.get("current", {}), **attrs}
        program_type = effective.get("program_type")
        if program_type == CampusProgram.ProgramType.LC_SESSION and effective.get("event_id"):
            raise serializers.ValidationError({"event_id": "Not allowed for an LC session."})
        if program_type == CampusProgram.ProgramType.WORKSHOP and effective.get("circle_meeting_id"):
            raise serializers.ValidationError({"circle_meeting_id": "Not allowed for a workshop."})
        return attrs


class MumentDetailsSerializer(serializers.Serializer):
    theme = serializers.CharField(max_length=150, required=False, allow_null=True, allow_blank=True)
    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)
    project_count = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    college_recognition = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    ig_ids = serializers.ListField(
        child=serializers.CharField(max_length=36), required=False, allow_empty=True,
    )

    def validate_ig_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Duplicate interest groups.")
        found = set(InterestGroup.objects.filter(id__in=value).values_list("id", flat=True))
        missing = [ig_id for ig_id in value if ig_id not in found]
        if missing:
            raise serializers.ValidationError(f"Interest groups not found: {', '.join(missing)}")
        return value


class IpDetailsSerializer(serializers.Serializer):
    # Required on create: the draft creates its impact_project row, whose ig_id is NOT NULL.
    ig_id = serializers.CharField(max_length=36)
    problem_statement = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    project_type = serializers.ChoiceField(
        choices=ImpactProject.ProjectType.choices, required=False, allow_null=True,
    )
    work_summary = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    beneficiaries = serializers.CharField(max_length=255, required=False, allow_null=True, allow_blank=True)
    beneficiary_count = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    reach = serializers.CharField(max_length=30, required=False, allow_null=True, allow_blank=True)

    def validate_ig_id(self, value):
        return _check_ig(value)


class CvpDetailsSerializer(serializers.Serializer):
    cvp_task_id = serializers.CharField(max_length=36, required=False, allow_null=True)

    def validate_cvp_task_id(self, value):
        if value and not CampusCvpTask.objects.filter(id=value, deleted_at__isnull=True).exists():
            raise serializers.ValidationError("CVP task not found.")
        # One submission per campus and task. An unchanged value isn't rechecked,
        # so a submission that already has a duplicate can still be edited.
        if (value and value != self.context["current"].get("cvp_task_id")
                and queries.cvp_claimed(value, self.context["org_id"], None)):
            raise serializers.ValidationError("Your campus already has another submission for this CVP task.")
        return value


# ── members, one serializer per type (LC has none) ───────────────────────────

class MumentMemberSerializer(serializers.Serializer):
    muid = serializers.CharField(max_length=100)
    user_type = serializers.ChoiceField(choices=[UserType.CORE_TEAM, UserType.PARTICIPANT])


class IpMemberSerializer(serializers.Serializer):
    muid = serializers.CharField(max_length=100)
    user_type = serializers.ChoiceField(choices=ImpactProjectUserLink.UserType.choices)
    contribution_type = serializers.ChoiceField(
        choices=ImpactProjectUserLink.ContributionType.choices, required=False, allow_null=True,
    )


class CvpMemberSerializer(serializers.Serializer):
    muid = serializers.CharField(max_length=100)
    user_type = serializers.ChoiceField(choices=[UserType.VOLUNTEER])


DETAILS_SERIALIZERS = {
    Type.LC: LcDetailsSerializer,
    Type.MUMENT: MumentDetailsSerializer,
    Type.IP: IpDetailsSerializer,
    Type.CVP: CvpDetailsSerializer,
}
MEMBER_SERIALIZERS = {
    Type.MUMENT: MumentMemberSerializer,
    Type.IP: IpMemberSerializer,
    Type.CVP: CvpMemberSerializer,
}


def validate_details(submission_type, data, org_id, partial=False, current=None):
    """`org_id` is the submitting campus."""
    serializer = DETAILS_SERIALIZERS[submission_type](
        data=data, partial=partial, context={"current": current or {}, "org_id": org_id},
    )
    if not serializer.is_valid():
        raise serializers.ValidationError({"details": serializer.errors})
    return serializer.validated_data


def validate_members(submission_type, members, sent):
    """Validate the members list for the type and attach each User.
    `sent` says whether the request contained a members key."""
    member_serializer = MEMBER_SERIALIZERS.get(submission_type)
    if member_serializer is None:
        # LC: participants live in the Drive folder, not in member rows.
        if sent:
            raise serializers.ValidationError({"members": "Not allowed for LC submissions."})
        return []
    serializer = member_serializer(data=members, many=True)
    if not serializer.is_valid():
        raise serializers.ValidationError({"members": serializer.errors})
    return _resolve_users(serializer.validated_data)


def _resolve_users(members):
    """Unknown, suspended (User.objects hides them) and repeated MUIDs are refused."""
    muids = [m["muid"] for m in members]
    repeated = sorted({muid for muid in muids if muids.count(muid) > 1})
    if repeated:
        raise serializers.ValidationError({"members": f"Repeated MUIDs: {', '.join(repeated)}"})
    users = {u.muid: u for u in User.objects.filter(muid__in=muids)}
    unknown = [muid for muid in muids if muid not in users]
    if unknown:
        raise serializers.ValidationError({"members": f"Unknown MUIDs: {', '.join(unknown)}"})
    return [{**m, "user": users[m["muid"]]} for m in members]


# ── create and edit ──────────────────────────────────────────────────────────

class SubmissionCreateSerializer(serializers.Serializer):
    """Context: {"org_id": the lead's campus}."""

    submission_type = serializers.ChoiceField(choices=Type.choices)
    title = serializers.CharField(max_length=200)
    description = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)
    drive_url = serializers.CharField(
        max_length=500, required=False, allow_null=True, allow_blank=True, validators=[http_url],
    )
    details = serializers.DictField(required=False, default=dict)
    members = serializers.ListField(
        child=serializers.DictField(), required=False, default=list, max_length=MAX_MEMBERS,
    )

    def validate(self, attrs):
        submission_type = attrs["submission_type"]
        attrs["details"] = validate_details(submission_type, attrs["details"], self.context["org_id"])
        attrs["members"] = validate_members(submission_type, attrs["members"], "members" in self.initial_data)
        return attrs


class SubmissionUpdateSerializer(serializers.Serializer):
    """Every key optional. `details` merges into the stored values; `members`,
    when sent, replaces the whole list. submission_type can't change.
    Context: {"submission": CampusSubmission}."""

    title = serializers.CharField(max_length=200, required=False)
    description = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)
    drive_url = serializers.CharField(
        max_length=500, required=False, allow_null=True, allow_blank=True, validators=[http_url],
    )
    details = serializers.DictField(required=False)
    members = serializers.ListField(child=serializers.DictField(), required=False, max_length=MAX_MEMBERS)

    def validate(self, attrs):
        submission = self.context["submission"]
        submission_type = submission.submission_type
        if "details" in attrs:
            attrs["details"] = validate_details(
                submission_type, attrs["details"], submission.org_id,
                partial=True, current=_current_details(submission),
            )
        if "members" in attrs:
            attrs["members"] = validate_members(submission_type, attrs["members"], sent=True)
        return attrs


def _current_details(submission):
    """Stored values that the detail checks need on a partial edit."""
    if submission.submission_type == Type.CVP:
        return {"cvp_task_id": submission.cvp_task_id}
    program = submission.campus_program if submission.submission_type == Type.LC else None
    if program is None:
        return {}
    return {
        "program_type": program.program_type,
        "circle_meeting_id": program.circle_meeting_id,
        "event_id": program.event_id,
    }


# ── list ─────────────────────────────────────────────────────────────────────

class SubmissionListItemSerializer(serializers.ModelSerializer):
    # Net ledger points (AWARD + REVERSAL); null when there are no ledger rows.
    points = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = CampusSubmission
        fields = [
            "id", "submission_type", "title", "status", "review_note",
            "points", "created_at", "updated_at",
        ]


# ── detail and timeline (read-only output) ───────────────────────────────────

def _user_brief(user):
    if user is None:
        return None
    return {"id": user.id, "muid": user.muid, "full_name": user.full_name}


def _live_igs(submission):
    return list(
        CampusSubmissionIgLink.objects
        .filter(submission=submission, deleted_at__isnull=True).select_related("ig").order_by("created_at")
    )


def _live_people(submission):
    return [
        {**_user_brief(link.user), "user_type": link.user_type}
        for link in CampusSubmissionUserLink.objects
        .filter(submission=submission, deleted_at__isnull=True).select_related("user").order_by("created_at")
    ]


def _lc_parts(submission):
    program = submission.campus_program
    if program is None:
        return {}, [], None
    igs = _live_igs(submission)
    details = {
        "program_type": program.program_type,
        "circle_meeting_id": program.circle_meeting_id,
        "event_id": program.event_id,
        "ig_id": igs[0].ig_id if igs else None,
        "ig": {"id": igs[0].ig_id, "name": igs[0].ig.name} if igs else None,
        "topic": program.topic,
        "start_date": program.start_date,
        "end_date": program.end_date,
        "mode": program.mode,
        "batch_department": program.batch_department,
        "participant_count": program.participant_count,
        "proof_types": program.proof_types_list,
    }
    linked = None
    if program.circle_meeting_id:
        meeting = program.circle_meeting
        circle = meeting.circle_id
        linked = {
            "type": "CIRCLE_MEETING", "id": meeting.id, "title": meeting.title, "meet_time": meeting.meet_time,
            "circle": {"id": circle.id, "title": circle.title},
        }
    elif program.event_id:
        event = program.event
        linked = {
            "type": "EVENT", "id": event.id, "title": event.title, "status": event.status,
            "start_datetime": event.start_datetime, "end_datetime": event.end_datetime,
        }
    return details, [], linked


def _mument_parts(submission):
    mument = submission.campus_mument
    if mument is None:
        return {}, [], None
    igs = _live_igs(submission)
    details = {
        "theme": mument.theme,
        "start_date": mument.start_date,
        "end_date": mument.end_date,
        "project_count": mument.project_count,
        "college_recognition": mument.college_recognition,
        "ig_ids": [link.ig_id for link in igs],
        "igs": [{"id": link.ig_id, "name": link.ig.name} for link in igs],
    }
    return details, _live_people(submission), None


def _ip_parts(submission):
    project = submission.impact_project
    if project is None:
        return {}, [], None
    details = {
        "ig_id": project.ig_id,
        "problem_statement": project.problem_statement,
        "project_type": project.project_type,
        "work_summary": project.work_summary,
        "beneficiaries": project.beneficiaries,
        "beneficiary_count": project.beneficiary_count,
        "reach": project.reach,
    }
    members = [
        {**_user_brief(link.user), "user_type": link.user_type, "contribution_type": link.contribution_type}
        for link in ImpactProjectUserLink.objects
        .filter(project=project).select_related("user").order_by("created_at")
    ]
    linked = {"type": "IMPACT_PROJECT", "id": project.id, "title": project.title}
    return details, members, linked


def _cvp_parts(submission):
    task = submission.cvp_task
    details = {"cvp_task_id": submission.cvp_task_id}
    linked = None
    if task is not None:
        linked = {
            "type": "CVP_TASK", "id": task.id, "title": task.title, "status": task.status,
            "start_date": task.start_date, "end_date": task.end_date,
        }
    return details, _live_people(submission), linked


_PARTS = {Type.LC: _lc_parts, Type.MUMENT: _mument_parts, Type.IP: _ip_parts, Type.CVP: _cvp_parts}


def submission_detail(submission):
    details, members, linked = _PARTS[submission.submission_type](submission)
    status = submission.status
    points = (
        CampusPointsLedger.objects.filter(submission=submission).aggregate(total=Sum("points"))["total"]
    )
    return {
        "id": submission.id,
        "submission_type": submission.submission_type,
        "title": submission.title,
        "description": submission.description,
        "status": status,
        "drive_url": submission.drive_url,
        "details": details,
        "members": members,
        "linked_record": linked,
        "points": points,
        "latest_review": {
            "note": submission.review_note,
            "reviewed_at": submission.reviewed_at,
            "reviewed_by": _user_brief(submission.reviewed_by),
        },
        "allowed_actions": {
            "edit": status in queries.EDITABLE_STATUSES,
            "delete": status in queries.DELETABLE_STATUSES,
            "submit": status in queries.SUBMIT_TRANSITIONS,
        },
        "created_by": _user_brief(submission.created_by),
        "created_at": submission.created_at,
        "updated_at": submission.updated_at,
    }


def timeline_entry(action_log):
    """One system_action_log row of the submission's history."""
    return {
        "action": action_log.action_type,
        "status": (action_log.new_data or {}).get("status"),
        "previous_status": (action_log.old_data or {}).get("status"),
        "note": action_log.remarks,
        "created_by": _user_brief(action_log.actor_user),
        "created_at": action_log.created_at,
    }
