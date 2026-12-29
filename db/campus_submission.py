"""Campus Submission & Scoring (Phase 1) models. Schema: DB migration 1.97.

`campus_submission` is one row per submission, whatever its type. It points to
the type's own data:
    LC      campus_program_id  -> campus_program
    MUMENT  campus_mument_id   -> campus_mument
    IP      impact_project_id  -> impact_project
    CVP     cvp_task_id        -> campus_cvp_task (the admin's task, open to every campus)
IGs (LC, MUMENT) are campus_submission_ig_link rows; people (MUMENT, CVP) are
campus_submission_user_link rows. IP uses impact_project.ig_id and
impact_project_user_link instead.

History (submit, review, revoke) is written to system_action_log; there is no
separate campus log table.

Soft delete follows Event / Comic: rows get `deleted_at` set, and queries
filter `deleted_at__isnull=True` themselves.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from db.events import Event
from db.impact_project import ImpactProject
from db.learning_circle import CircleMeetingLog
from db.organization import Organization
from db.task import InterestGroup
from db.user import User


def _uuid():
    return str(uuid.uuid4())


class CampusCvpTask(models.Model):
    """A CVP task created by an admin. Every task is open to every campus."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        ACTIVE = "ACTIVE", "Active"
        CLOSED = "CLOSED", "Closed"

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    title = models.CharField(max_length=150)
    description = models.TextField()
    deliverables = models.TextField()
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="campus_cvp_task_created_by")
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="campus_cvp_task_updated_by")
    deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   db_column="deleted_by", related_name="campus_cvp_task_deleted_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "campus_cvp_task"
        indexes = [
            models.Index(fields=["status", "end_date"], name="idx_campus_cvp_task_status_end"),
        ]


class CampusProgram(models.Model):
    """LC details: an LC session (circle_meeting) or a workshop (event)."""

    class ProgramType(models.TextChoices):
        LC_SESSION = "LC_SESSION", "LC Session"
        WORKSHOP = "WORKSHOP", "Workshop"

    class Mode(models.TextChoices):
        ONLINE = "ONLINE", "Online"
        OFFLINE = "OFFLINE", "Offline"

    class ProofType(models.TextChoices):
        REPOSITORY = "REPOSITORY", "Repository"
        DEPLOYMENT = "DEPLOYMENT", "Deployment"
        BLOG = "BLOG", "Blog"
        RECORDING = "RECORDING", "Recording"
        OUTCOME_SUMMARY = "OUTCOME_SUMMARY", "Outcome Summary"

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    program_type = models.CharField(max_length=20, choices=ProgramType.choices)
    circle_meeting = models.ForeignKey(CircleMeetingLog, on_delete=models.PROTECT, null=True, blank=True,
                                       db_column="circle_meeting_id", related_name="campus_program_circle_meeting")
    event = models.ForeignKey(Event, on_delete=models.PROTECT, null=True, blank=True,
                              db_column="event_id", related_name="campus_program_event")
    topic = models.CharField(max_length=200, blank=True, null=True)
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    mode = models.CharField(max_length=10, choices=Mode.choices, blank=True, null=True)
    batch_department = models.CharField(max_length=150, blank=True, null=True)
    participant_count = models.IntegerField(blank=True, null=True)
    # Comma-separated ProofType values.
    proof_types = models.CharField(max_length=100, blank=True, null=True)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="campus_program_created_by")
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="campus_program_updated_by")
    deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   db_column="deleted_by", related_name="campus_program_deleted_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "campus_program"
        constraints = [
            # The wrong source column for the type must stay NULL.
            models.CheckConstraint(
                check=(
                    (Q(program_type="LC_SESSION") & Q(event__isnull=True)) |
                    (Q(program_type="WORKSHOP") & Q(circle_meeting__isnull=True))
                ),
                name="chk_campus_program_source",
            ),
        ]
        indexes = [
            models.Index(fields=["start_date", "end_date"], name="idx_campus_program_dates"),
        ]

    @property
    def proof_types_list(self):
        return self.proof_types.split(",") if self.proof_types else []

    def set_proof_types(self, values):
        self.proof_types = ",".join(values) if values else None


class CampusMument(models.Model):
    """Mument details. end_date >= start_date + 30 days, checked on submit."""

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    theme = models.CharField(max_length=150, blank=True, null=True)
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    project_count = models.IntegerField(blank=True, null=True)
    college_recognition = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="campus_mument_created_by")
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="campus_mument_updated_by")
    deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   db_column="deleted_by", related_name="campus_mument_deleted_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "campus_mument"
        indexes = [
            models.Index(fields=["start_date", "end_date"], name="idx_campus_mument_dates"),
        ]


class CampusSubmission(models.Model):
    class SubmissionType(models.TextChoices):
        LC = "LC", "Learning Circle"
        MUMENT = "MUMENT", "Mument"
        IP = "IP", "Impact Project"
        CVP = "CVP", "Campus Volunteer Points"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
        CHANGES_REQUESTED = "CHANGES_REQUESTED", "Changes Requested"
        REJECTED = "REJECTED", "Rejected"
        RESUBMITTED = "RESUBMITTED", "Resubmitted"
        APPROVED = "APPROVED", "Approved"
        REVOKED = "REVOKED", "Revoked"

    # Phase 1 points per approved submission.
    POINTS = {"LC": 50, "MUMENT": 100, "IP": 200, "CVP": 100}
    FORMULA_VERSION = "phase1-v1"

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    org = models.ForeignKey(Organization, on_delete=models.PROTECT, db_column="org_id",
                            related_name="campus_submission_org")
    submission_type = models.CharField(max_length=10, choices=SubmissionType.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    title = models.CharField(max_length=200)
    description = models.CharField(max_length=500, blank=True, null=True)
    drive_url = models.CharField(max_length=500, blank=True, null=True)
    # One link per type; the one-to-ones mirror the UNIQUE keys. A draft may have no link yet.
    campus_program = models.OneToOneField(CampusProgram, on_delete=models.PROTECT, null=True, blank=True,
                                          db_column="campus_program_id", related_name="campus_submission")
    campus_mument = models.OneToOneField(CampusMument, on_delete=models.PROTECT, null=True, blank=True,
                                         db_column="campus_mument_id", related_name="campus_submission")
    impact_project = models.OneToOneField(ImpactProject, on_delete=models.SET_NULL, null=True, blank=True,
                                          db_column="impact_project_id", related_name="campus_submission")
    cvp_task = models.ForeignKey(CampusCvpTask, on_delete=models.PROTECT, null=True, blank=True,
                                 db_column="cvp_task_id", related_name="campus_submission_cvp_task")
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    db_column="reviewed_by", related_name="campus_submission_reviewed_by")
    reviewed_at = models.DateTimeField(blank=True, null=True)
    review_note = models.CharField(max_length=500, blank=True, null=True)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="campus_submission_created_by")
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="campus_submission_updated_by")
    deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   db_column="deleted_by", related_name="campus_submission_deleted_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "campus_submission"
        constraints = [
            # A link of the wrong type must stay NULL. impact_project_id isn't in the
            # DB CHECK (MySQL refuses it alongside ON DELETE SET NULL), so not here either.
            models.CheckConstraint(
                check=(
                    (Q(campus_program__isnull=True) | Q(submission_type="LC")) &
                    (Q(campus_mument__isnull=True) | Q(submission_type="MUMENT")) &
                    (Q(cvp_task__isnull=True) | Q(submission_type="CVP"))
                ),
                name="chk_campus_submission_link",
            ),
        ]
        indexes = [
            models.Index(fields=["cvp_task", "org"], name="idx_campus_sub_cvp_task_org"),
            models.Index(fields=["org", "status"], name="idx_campus_sub_org_status"),
            models.Index(fields=["status", "updated_at"], name="idx_campus_sub_status_upd"),
            models.Index(fields=["submission_type", "status"], name="idx_campus_sub_type_status"),
        ]


class CampusSubmissionIgLink(models.Model):
    """IGs of a submission: one for LC, one or more for MUMENT."""

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    submission = models.ForeignKey(CampusSubmission, on_delete=models.CASCADE, db_column="submission_id",
                                   related_name="campus_submission_ig_link_submission")
    ig = models.ForeignKey(InterestGroup, on_delete=models.PROTECT, db_column="ig_id",
                           related_name="campus_submission_ig_link_ig")
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="campus_submission_ig_link_created_by")
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="campus_submission_ig_link_updated_by")
    deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   db_column="deleted_by", related_name="campus_submission_ig_link_deleted_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "campus_submission_ig_link"
        constraints = [
            models.UniqueConstraint(fields=["submission", "ig"], name="uq_campus_submission_ig_link_submission_ig"),
        ]


class CampusSubmissionUserLink(models.Model):
    """People of a MUMENT or CVP submission, one user_type per person.
    CVP volunteers never get karma."""

    class UserType(models.TextChoices):
        CORE_TEAM = "CORE_TEAM", "Core Team"
        PARTICIPANT = "PARTICIPANT", "Participant"
        VOLUNTEER = "VOLUNTEER", "Volunteer"

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    submission = models.ForeignKey(CampusSubmission, on_delete=models.CASCADE, db_column="submission_id",
                                   related_name="campus_submission_user_link_submission")
    user = models.ForeignKey(User, on_delete=models.CASCADE, db_column="user_id",
                             related_name="campus_submission_user_link_user")
    user_type = models.CharField(max_length=20, choices=UserType.choices)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="campus_submission_user_link_created_by")
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="campus_submission_user_link_updated_by")
    deleted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   db_column="deleted_by", related_name="campus_submission_user_link_deleted_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "campus_submission_user_link"
        constraints = [
            models.UniqueConstraint(fields=["submission", "user"],
                                    name="uq_campus_submission_user_link_submission_user"),
        ]


class CampusMonthlyKarma(models.Model):
    """Student karma of a college in one IST month, for the Campus Score board.
    Written by mu_celery.campus_score_cron. Points are not stored here; they are
    read from campus_points_ledger."""

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, db_column="org_id",
                            related_name="campus_monthly_karma_org")
    year = models.SmallIntegerField()
    month = models.PositiveSmallIntegerField()
    student_karma = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = False
        db_table = "campus_monthly_karma"
        constraints = [
            models.UniqueConstraint(fields=["org", "year", "month"], name="uq_campus_monthly_karma"),
        ]


class CampusPointsLedger(models.Model):
    """Insert-only. AWARD rows on approve, negative REVERSAL rows on revoke."""

    class EntryType(models.TextChoices):
        AWARD = "AWARD", "Award"
        REVERSAL = "REVERSAL", "Reversal"

    id = models.CharField(primary_key=True, max_length=36, default=_uuid)
    org = models.ForeignKey(Organization, on_delete=models.PROTECT, db_column="org_id",
                            related_name="campus_points_ledger_org")
    submission = models.ForeignKey(CampusSubmission, on_delete=models.PROTECT, db_column="submission_id",
                                   related_name="campus_points_ledger_submission")
    submission_type = models.CharField(max_length=10, choices=CampusSubmission.SubmissionType.choices)
    entry_type = models.CharField(max_length=10, choices=EntryType.choices)
    points = models.IntegerField()
    formula_version = models.CharField(max_length=20)
    remarks = models.CharField(max_length=500, blank=True, null=True)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), null=True, blank=True,
                                   db_column="created_by", related_name="campus_points_ledger_created_by")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = "campus_points_ledger"
        constraints = [
            models.UniqueConstraint(fields=["submission", "entry_type"],
                                    name="uq_campus_points_ledger_submission_entry"),
        ]
        indexes = [
            models.Index(fields=["org", "submission_type"], name="idx_campus_pl_org_type"),
        ]
