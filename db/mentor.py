import uuid
from django.db import models
from django.conf import settings
from db.user import User
from db.task import InterestGroup

class MentorshipSession(models.Model):
    class Mode(models.TextChoices):
        ONLINE = 'ONLINE', 'Online'
        OFFLINE = 'OFFLINE', 'Offline'
        HYBRID = 'HYBRID', 'Hybrid'

    class Status(models.TextChoices):
        REQUESTED = 'REQUESTED', 'Requested'
        SCHEDULED = 'SCHEDULED', 'Scheduled'
        PENDING_APPROVAL = 'PENDING_APPROVAL', 'Pending_Approval'
        COMPLETED = 'COMPLETED', 'Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'
        REJECTED = 'REJECTED', 'Rejected'

    class SessionType(models.TextChoices):
        IG_SESSION      = 'IG_SESSION',      'IG_Session'
        CAMPUS_SESSION  = 'CAMPUS_SESSION',  'Campus_Session'
        COMPANY_SESSION = 'COMPANY_SESSION', 'Company_Session'

    class RecurrenceType(models.TextChoices):
        DAILY   = 'DAILY',   'Daily'
        WEEKLY  = 'WEEKLY',  'Weekly'
        MONTHLY = 'MONTHLY', 'Monthly'

    @classmethod
    def from_db(cls, db, field_names, values):
        # Sessions created before 1.91 store 'ig_session' / 'campus_session' /
        # 'company_session'. db-scripts alter-1.91.sql upper-cases them, but read
        # them as the new values anyway so Python comparisons such as
        # session.session_type == SessionType.IG_SESSION never depend on that
        # backfill. (DB filters already match: the column is case-insensitive.)
        instance = super().from_db(db, field_names, values)
        session_type = instance.__dict__.get('session_type')
        if isinstance(session_type, str) and not session_type.isupper():
            instance.session_type = session_type.upper()
        return instance

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    session_type = models.CharField(max_length=20, choices=SessionType.choices, default=SessionType.IG_SESSION)
    entity_id = models.CharField(max_length=36, blank=True, null=True)
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True, null=True)
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.ONLINE)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    meeting_link = models.CharField(max_length=500, blank=True, null=True)
    venue = models.CharField(max_length=255, blank=True, null=True)
    status = models.CharField(max_length=20, choices=Status.choices)
    max_participants = models.IntegerField(blank=True, null=True)
    is_deleted = models.BooleanField(default=False)
    
    is_recurring = models.BooleanField(default=False)
    recurrence_type = models.CharField(max_length=20, choices=RecurrenceType.choices, blank=True, null=True)
    recurrence_interval = models.IntegerField(blank=True, null=True)
    recurrence_end_date = models.DateField(blank=True, null=True)
    parent_session = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, db_column='parent_session_id', related_name='child_sessions')

    created_by = models.ForeignKey(User, on_delete=models.CASCADE, db_column="created_by", related_name="mentorship_session_created_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(User, on_delete=models.CASCADE, db_column="updated_by", related_name="mentorship_session_updated_by")
    updated_at = models.DateTimeField(auto_now=True)
    
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, db_column="approved_by", related_name="mentorship_session_approved_by")
    approved_at = models.DateTimeField(blank=True, null=True)

    # Populated when a student creates the session request. NULL for mentor-created sessions.
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, db_column="requested_by", related_name="mentorship_session_requested_by")

    class Meta:
        managed = False
        db_table = 'mentorship_session'

class MentorAvailabilitySlot(models.Model):
    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    mentor_user = models.ForeignKey(User, on_delete=models.CASCADE, db_column="mentor_user_id", related_name="availability_slots")
    ig = models.ForeignKey(InterestGroup, on_delete=models.SET_NULL, null=True, db_column="ig_id", related_name="availability_slots")
    weekday = models.SmallIntegerField() # 1=Mon ... 7=Sun
    start_time = models.TimeField()
    end_time = models.TimeField()
    timezone = models.CharField(max_length=64, default="Asia/Kolkata")
    is_active = models.BooleanField(default=True)
    valid_from = models.DateField(blank=True, null=True)
    valid_to = models.DateField(blank=True, null=True)
    
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, db_column="created_by", related_name="mentor_availability_slot_created_by")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(User, on_delete=models.CASCADE, db_column="updated_by", related_name="mentor_availability_slot_updated_by")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = False
        db_table = 'mentor_availability_slot'

class MentorshipSessionUserLink(models.Model):
    class ParticipantRole(models.TextChoices):
        MENTOR = 'MENTOR', 'Mentor'
        MENTEE = 'MENTEE', 'Mentee'
        CO_MENTOR = 'CO_MENTOR', 'Co-Mentor'

    class AttendanceStatus(models.TextChoices):
        INVITED = 'INVITED', 'Invited'
        ATTENDED = 'ATTENDED', 'Attended'
        ABSENT = 'ABSENT', 'Absent'

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    session = models.ForeignKey(MentorshipSession, on_delete=models.CASCADE, db_column="session_id", related_name="participant_links")
    user = models.ForeignKey(User, on_delete=models.CASCADE, db_column="user_id", related_name="mentorship_session_links")
    participant_role = models.CharField(max_length=20, choices=ParticipantRole.choices)
    attendance_status = models.CharField(max_length=20, choices=AttendanceStatus.choices, default=AttendanceStatus.INVITED)
    progress_note = models.CharField(max_length=500, blank=True, null=True)
    feedback = models.TextField(blank=True, null=True)
    # 1-5 rating left by a MENTEE about the MENTOR of the session — the
    # numeric counterpart to the free-text `feedback`, rolled up into the
    # mentor's public profile / admin review queue (addon §6.6).
    rating = models.PositiveSmallIntegerField(blank=True, null=True)
    contributed_minutes = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = 'mentorship_session_user_link'
        unique_together = [('session', 'user', 'participant_role')]


class IgOpportunity(models.Model):

    class OpportunityType(models.TextChoices):
        CHALLENGE = 'CHALLENGE', 'Challenge'
        INTERNSHIP = 'INTERNSHIP', 'Internship'
        HACKATHON = 'HACKATHON', 'Hackathon'
        JOB = 'JOB', 'Job'

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        PUBLISHED = 'PUBLISHED', 'Published'
        CLOSED = 'CLOSED', 'Closed'
        ARCHIVED = 'ARCHIVED', 'Archived'

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    ig = models.ForeignKey(
        InterestGroup, on_delete=models.SET_NULL,
        null=True, blank=True,
        db_column='ig_id', related_name='ig_opportunities'
    )
    # Org-scoped opportunity (COMPANY_MENTOR / CAMPUS_MENTOR).
    # Either ig or org must be set; both can be set for campus+IG opps.
    org = models.ForeignKey(
        'db.Organization',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        db_column='org_id',
        related_name='org_opportunities'
    )
    type = models.CharField(max_length=15, choices=OpportunityType.choices)
    title = models.CharField(max_length=150)
    description = models.TextField()
    eligibility = models.TextField(null=True, blank=True)
    application_url = models.CharField(max_length=500, null=True, blank=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID),
        db_column='created_by', related_name='ig_opportunity_created_by'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(
        User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID),
        db_column='updated_by', related_name='ig_opportunity_updated_by'
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = False
        db_table = 'ig_opportunity'


class MentorKarmaAward(models.Model):
    """
    Tracks karma awarded by an admin to a mentor after a completed session.
    One award per (session, mentor) pair — enforced by unique_together.
    The kal_id FK is set after the KarmaActivityLog row is created.
    """
    id         = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    session    = models.ForeignKey(
        MentorshipSession, on_delete=models.CASCADE,
        db_column='session_id', related_name='karma_awards'
    )
    mentor     = models.ForeignKey(
        User, on_delete=models.CASCADE,
        db_column='mentor_id', related_name='mentor_karma_awards'
    )
    karma      = models.IntegerField()
    note       = models.CharField(max_length=500, null=True, blank=True)
    awarded_by = models.ForeignKey(
        User, on_delete=models.CASCADE,
        db_column='awarded_by', related_name='mentor_karma_awards_given'
    )
    awarded_at = models.DateTimeField()
    # Linked KarmaActivityLog row — set after KAL is created
    kal_id     = models.CharField(max_length=36, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = 'mentor_karma_award'
        unique_together = [('session', 'mentor')]


class SystemActionLog(models.Model):

    class ActionType(models.TextChoices):
        MENTOR_APP_SUBMITTED = 'MENTOR_APP_SUBMITTED', 'Mentor App Submitted'
        MENTOR_VERIFY    = 'MENTOR_VERIFY',    'Mentor Verify'
        MENTOR_DEACTIVATE = 'MENTOR_DEACTIVATE', 'Mentor Deactivate'
        DELEGATE_INVITED = 'DELEGATE_INVITED', 'Delegate Invited'
        DELEGATE_RESPONDED = 'DELEGATE_RESPONDED', 'Delegate Responded'
        DELEGATE_REVOKED = 'DELEGATE_REVOKED', 'Delegate Revoked'
        MENTOR_REACTIVATE = 'MENTOR_REACTIVATE', 'Mentor Reactivate'
        TASK_CREATE      = 'TASK_CREATE',      'Task Create'
        TASK_UPDATE      = 'TASK_UPDATE',      'Task Update'
        TASK_RESUBMIT    = 'TASK_RESUBMIT',    'Task Resubmit'
        TASK_DELETE      = 'TASK_DELETE',      'Task Delete'
        TASK_REVIEW      = 'TASK_REVIEW',      'Task Review'
        EVENT_REVIEW     = 'EVENT_REVIEW',     'Event Review'
        SESSION_CREATE   = 'SESSION_CREATE',   'Session Create'
        SESSION_UPDATE   = 'SESSION_UPDATE',   'Session Update'
        SESSION_STATUS   = 'SESSION_STATUS',   'Session Status'
        KARMA_AWARD      = 'KARMA_AWARD',      'Karma Award'
        MANUAL_HOURS_LOG = 'MANUAL_HOURS_LOG', 'Manual Hours Log'
        IG_CONTENT_UPDATE = 'IG_CONTENT_UPDATE', 'IG Content Update'
        OPPORTUNITY_POST = 'OPPORTUNITY_POST', 'Opportunity Post'
        INTERN_TASK_UPDATE = 'INTERN_TASK_UPDATE', 'Intern Task Update'
        INTERN_TASK_APPRAISE = 'INTERN_TASK_APPRAISE', 'Intern Task Appraise'
        INTERN_TASK_APPRAISE_REVERT = 'INTERN_TASK_APPRAISE_REVERT', 'Intern Task Appraise Revert'
        INTERN_LEAVE_REQUEST = 'INTERN_LEAVE_REQUEST', 'Intern Leave Request'
        INTERN_LEAVE_REVIEW = 'INTERN_LEAVE_REVIEW', 'Intern Leave Review'
        INTERN_TIMESHEET_EDIT = 'INTERN_TIMESHEET_EDIT', 'Intern Timesheet Edit'
        INTERN_GUILD_REASSIGN = 'INTERN_GUILD_REASSIGN', 'Intern Guild Reassign'
        MENTOR_APPLY          = 'MENTOR_APPLY',          'Mentor Apply'
        MENTOR_NOMINATE       = 'MENTOR_NOMINATE',       'Mentor Nominate'
        COMPANY_MENTOR_VERIFY = 'COMPANY_MENTOR_VERIFY', 'Company Mentor Verify'
        JOB_APPROVE           = 'JOB_APPROVE',           'Job Approve'
        JOB_REJECT            = 'JOB_REJECT',            'Job Reject'
        COMPANY_EVENT_APPROVE = 'COMPANY_EVENT_APPROVE', 'Company Event Approve'
        COMPANY_EVENT_REJECT = 'COMPANY_EVENT_REJECT', 'Company Event Reject'
        CAMPUS_EVENT_APPROVE = 'CAMPUS_EVENT_APPROVE', 'Campus Event Approve'
        CAMPUS_EVENT_REJECT = 'CAMPUS_EVENT_REJECT', 'Campus Event Reject'
        IG_EVENT_APPROVE = 'IG_EVENT_APPROVE', 'IG Event Approve'
        IG_EVENT_REJECT = 'IG_EVENT_REJECT', 'IG Event Reject'
        IMPACT_PROJECT_PUBLISH = 'IMPACT_PROJECT_PUBLISH', 'Impact Project Publish'
        COMPANY_DEACTIVATED   = 'COMPANY_DEACTIVATED',   'Company Deactivated'
        NOTIF_BROADCAST_CREATE = 'NOTIF_BROADCAST_CREATE', 'Created announcement'
        NOTIF_BROADCAST_SEND = 'NOTIF_BROADCAST_SEND', 'Sent announcement to everyone'
        NOTIF_BROADCAST_UPDATE = 'NOTIF_BROADCAST_UPDATE', 'Edited announcement'
        NOTIF_BROADCAST_DELETE = 'NOTIF_BROADCAST_DELETE', 'Deleted announcement'
        NOTIF_BROADCAST_DEL_ALL = 'NOTIF_BROADCAST_DEL_ALL', 'Deleted all announcements'
        PUSH_CAMPAIGN_CREATE = 'PUSH_CAMPAIGN_CREATE', 'Created push campaign'
        PUSH_CAMPAIGN_SEND = 'PUSH_CAMPAIGN_SEND', 'Sent push campaign'
        PUSH_CAMPAIGN_CANCEL = 'PUSH_CAMPAIGN_CANCEL', 'Cancelled push campaign'
        PUSH_TEST_SEND = 'PUSH_TEST_SEND', 'Sent test push'
        PUSH_CONFIG_UPDATE = 'PUSH_CONFIG_UPDATE', 'Changed push settings'
        # Campus Score (added to the MySQL ENUM by DB migration 1.97)
        CAMPUS_SUB_SUBMIT = 'CAMPUS_SUB_SUBMIT', 'Campus Submission Submit'
        CAMPUS_SUB_REVIEW = 'CAMPUS_SUB_REVIEW', 'Campus Submission Review'
        CAMPUS_POINTS_REVERSE = 'CAMPUS_POINTS_REVERSE', 'Campus Points Reverse'
        CVP_TASK_MANAGE = 'CVP_TASK_MANAGE', 'CVP Task Manage'

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    # The column is an ENUM; max_length only has to fit the longest value.
    action_type = models.CharField(max_length=30, choices=ActionType.choices)
    actor_user = models.ForeignKey(
        User, on_delete=models.CASCADE,
        db_column='actor_user_id', related_name='system_actions_as_actor'
    )
    subject_user = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        db_column='subject_user_id', related_name='system_actions_as_subject'
    )
    ig = models.ForeignKey(
        InterestGroup, on_delete=models.SET_NULL,
        null=True, blank=True, db_column='ig_id',
        related_name='system_action_logs'
    )
    # Generic entity reference (e.g. 'events', 'mentorship_session')
    entity_name = models.CharField(max_length=50)
    entity_id = models.CharField(max_length=36)
    old_data = models.JSONField(null=True, blank=True)
    new_data = models.JSONField(null=True, blank=True)
    remarks = models.CharField(max_length=500, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = 'system_action_log'
