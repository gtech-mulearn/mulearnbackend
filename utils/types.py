from enum import Enum


class ManagementType(Enum):
    CAMPUS = "Campus"
    HACKATHON = "Hackathon"
    USER_MANAGEMENT = "User Management"
    MANAGE_ORGANIZATION = "Manage Organization"
    TASK_MANAGEMENT = "Task Management"
    INTEREST_GROUP = "Interest Group"
    COLLEGE_LEVELS = "College Levels"
    KARMA_VOUCHER = "Karma Voucher"
    ERROR_LOG = "Error Log"
    DYNAMIC_TYPE = "Dynamic Type"
    MANAGE_ROLES = "Manage Roles"
    MANAGE_LOCATIONS = "Manage Locations"
    CHANNELS = "Channels"
    URL_SHORTENER = "Url Shortener"
    DISCORD_MODERATION = "Discord Moderation"
    PUSH_NOTIFICATIONS = "Push Notifications"
    ACHIEVEMENT_MANAGEMENT = "Achievement Management"
    LC_REPORTS = "LC Reports"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class RoleType(Enum):
    ADMIN = "Admins"
    DISCORD_MANAGER = "Discord Moderator"
    EX_OFFICIAL = "Ex Official"
    FELLOW = "Fellow"
    ASSOCIATE = "Associate"
    ZONAL_CAMPUS_LEAD = "Zonal Campus Lead"
    APPRAISER = "Appraiser"
    DISTRICT_CAMPUS_LEAD = "District Campus Lead"
    MENTOR = "Mentor"
    INTERN = "Intern"
    INTERN_LEAD = "Intern Lead"
    CAMPUS_LEAD = "Campus Lead"
    BOT_DEV = "Bot Dev"
    PRE_MEMBER = "Pre Member"
    SUSPEND = "Suspended"
    STUDENT = "Student"
    ENABLER = "Enabler"
    TECH_TEAM = "Tech Team"
    IG_LEAD = "IG Lead"
    CAMPUS_ACTIVATION_TEAM = "Campus Activation Team"
    LEAD_ENABLER = "Lead Enabler"
    MULEARNER = "Mulearner"
    COMPANY = "Company"
    COMIC_ADMIN = "Comic Admin"

    @classmethod
    def IG_CAMPUS_LEAD_ROLE(cls, ig_code: str):
        return f"{ig_code} CampusIGLead"

    @classmethod
    def IG_CAMPUS_COLEAD_ROLE(cls, ig_code: str):
        return f"{ig_code} CampusIGCoLead"

    @classmethod
    def IG_LEAD_ROLE(cls, ig_code: str):
        return f"{ig_code} IGLead"

    @classmethod
    def IG_CLUSTER_LEAD_ROLE(cls, cluster: str):
        return f"{cluster} ClusterIGLead"


# Roles named on activity-log entries (api/notification/audit.py). Not an
# access rule: announcements, pushes and the activity log need a verified
# Admin or the Push Notifications capability (utils.permission.capability_required).
TEAM_ROLES: tuple[str, ...] = (
    RoleType.ADMIN.value,
    RoleType.FELLOW.value,
    RoleType.ASSOCIATE.value,
)


class OrganizationType(Enum):
    COLLEGE = "College"
    COMPANY = "Company"
    COMMUNITY = "Community"
    SCHOOL = "School"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class WebHookActions(Enum):
    SEPARATOR = "<|=|>"
    CREATE = "create"
    EDIT = "edit"
    DELETE = "delete"
    UPDATE = "update"


class MainRoles(Enum):
    STUDENT = "Student"
    MENTOR = "Mentor"
    ENABLER = "Enabler"


class WebHookCategory(Enum):
    INTEREST_GROUP = "ig"
    COMMUNITY = "community"
    ROLE = "role"
    USER_ROLE = "user-role"
    USER = "user"
    USER_NAME = "user-name"
    USER_PROFILE = "user-profile"
    BULK_ROLE = "bulk-role"
    KARMA_INFO = "karma-info"


class RefferalType(Enum):
    KARMA = "Karma"
    MUCOIN = "Mucoin"


class IntegrationType(Enum):
    KKEM = "DWMS"


class InterestGroupStatus(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    REQUESTED = "requested"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class InterestGroupCluster(Enum):
    MAKER = "maker"
    CODER = "coder"
    CREATIVE = "creative"
    MANAGER = "manager"
    OTHERS = "others"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class TasksTypesHashtag(Enum):
    REFERRAL = "referral"
    MUCOIN = "mucoin"
    GITHUB = "social_github"
    FACEBOOK = "social_facebook"
    INSTAGRAM = "social_instagram"
    LINKEDIN = "social_linkedin"
    DRIBBLE = "social_dribble"
    BEHANCE = "social_behance"
    STACKOVERFLOW = "social_stackoverflow"
    MEDIUM = "social_medium"


class Events(Enum):
    LEARNING_FEST = "LearningFest"
    TOP_100_CODERS = "Top100"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class Lc(Enum):
    RECORD_SUBMIT_KARMA = 20
    RECORD_SUBMIT_HASHTAG = "#lcmeetreport"
    # Karma for creating a learning circle
    MEET_CREATE_KARMA = 1
    MEET_CREATE_HASHTAG = "#lc-meet-create"
    # Karma for joining a learning circle
    MEET_JOIN_KARMA = 1
    MEET_JOIN_HASHTAG = "#lc-meet-join"
    # Karma for submitting an attendee report
    ATTENDEE_REPORT_SUBMIT_KARMA = 2
    ATTENDEE_REPORT_SUBMIT_HASHTAG = "#lc-attendee-report"
    # Karma for submitting a learning circle report
    LC_REPORT_KARMA = 5
    LC_REPORT_HASHTAG = "#lc-meet-report"
    # karma when appraiser approved
    VERIFY_MAX_KARMA = 200
    VERIFY_HASHTAG = "#lc-meet-verify"


class CouponResponseKey(Enum):
    DISCOUNT_TYPE = "discount_type"
    DISCOUNT_VALUE = "discount_value"
    TICKET = "ticket"


class DiscountTypes(Enum):
    PERCENTAGE = "percentage"
    AMOUNT = "amount"


class LaunchPadLevels(Enum):
    LEVEL_1 = "IEEE Launchpad Level 1"
    LEVEL_2 = "IEEE Launchpad Level 2"
    LEVEL_3 = "IEEE Launchpad Level 3"
    LEVEL_4 = "IEEE Launchpad Level 4"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class LaunchPadRoles(Enum):
    ADMIN = "IEEEAdmin"
    DC = "IEEEDC"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class TFPTasksHashtags(Enum):
    SCRATCH = "#tfp2.0-scratch"
    COMMAND_LINE = "#tfp2.0-command-line"
    GIT_GITHUB = "#tfp2.0-git-github"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class LearningCircleRecurrenceType(Enum):
    WEEKLY = "weekly"
    MONTHLY = "monthly"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


class UnitType(Enum):
    LEVEL = "level"
    KARMA = "karma"
    TASK = "task"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]


DEFAULT_HACKATHON_FORM_FIELDS = {
    "name": "system",
    "gender": "system",
    "email": "system",
    "mobile": "system",
    "college": "system",
    "experience": "input",
    "github": "input",
    "linkedin": "input",
    "bio": "input",
}


class SocialPlatformType(Enum):
    INSTAGRAM = "instagram"
    LINKEDIN = "linkedin"
    TWITTER = "twitter"
    FACEBOOK = "facebook"
    YOUTUBE = "youtube"
    DISCORD = "discord"
    GITHUB = "github"
    WEBSITE = "website"
    OTHER = "other"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]

class InternHashtag(Enum):
    DAILY_LOG_KARMA = 0
    DAILY_LOG_HASHTAG = "#intern-daily-log"
    MONTHLY_REVIEW_KARMA = 10
    MONTHLY_REVIEW_HASHTAG = "#intern-monthly-review"
    TASK_VERIFIED_HASHTAG = "#intern-task-verified"

class InternKarmaSource(Enum):
    """source in intern_karma_activity_log: what the karma was given for."""
    # Old flow only: a Lead typed the karma while verifying. Nothing writes it now.
    TASK_VERIFIED = "TASK_VERIFIED"
    # An Appraiser approved a verified task (utils/intern_task_karma.py).
    TASK_APPRAISED = "TASK_APPRAISED"
    DAILY_LOG = "DAILY_LOG"
    MONTHLY_REVIEW = "MONTHLY_REVIEW"

class InternGuild(Enum):
    FRONTEND = "Frontend Guild"
    BACKEND = "Backend Guild"
    DESIGN = "Design Guild"
    MOBILE = "Mobile Guild"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]

class InternTaskStatus(Enum):
    NOT_STARTED = "NOT_STARTED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    WAITING_FOR_REVIEW = "WAITING_FOR_REVIEW"
    ON_HOLD = "ON_HOLD"
    OVERDUE = "OVERDUE"

    @classmethod
    def intern_editable(cls):
        """Statuses an intern can set manually."""
        return [cls.IN_PROGRESS.value, cls.COMPLETED.value, cls.ON_HOLD.value, cls.WAITING_FOR_REVIEW.value]

    @classmethod
    def submitted(cls):
        """Statuses that mean the work was handed in and waits for the Lead."""
        return [cls.COMPLETED.value, cls.WAITING_FOR_REVIEW.value]

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]

class InternTaskComplexity(Enum):
    LOW = ("LOW", 1)
    MEDIUM = ("MEDIUM", 2)
    HIGH = ("HIGH", 3)
    CRITICAL = ("CRITICAL", 5)

class InternTaskRating(Enum):
    """Quality rating of a task: suggested by the Lead, decided by the Appraiser."""
    NEEDS_IMPROVEMENT = "NEEDS_IMPROVEMENT"
    GOOD = "GOOD"
    EXCELLENT = "EXCELLENT"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]

class InternLateReasonStatus(Enum):
    """Whether the reason for a late submission was accepted (no late cut) or not."""
    ACCEPTED = "ACCEPTED"
    NOT_ACCEPTED = "NOT_ACCEPTED"

    @classmethod
    def get_all_values(cls):
        return [member.value for member in cls]

class InternTaskAppraisalStatus(Enum):
    """
    intern_task.appraisal_status. NULL until a Lead verifies the task, and on
    tasks verified before appraisals existed.
    """
    PENDING = "PENDING"    # verified by the Lead, waiting for an Appraiser
    APPROVED = "APPROVED"  # appraised, karma credited
    RETURNED = "RETURNED"  # sent back to the Lead (is_verified is False again)

class InternAppraisalRecordStatus(Enum):
    """intern_task_appraisal.status."""
    APPROVED = "APPROVED"
    REVERTED = "REVERTED"

class InternSubmissionStatus(Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class InternLeaveType(Enum):
    SICK = "SICK"
    CASUAL = "CASUAL"
    EMERGENCY = "EMERGENCY"

class InternLeaveStatus(Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"

class InternStatus(Enum):
    """
    An intern's standing in a team membership. ON_LEAVE only comes from approved
    leave; INACTIVE from the tenure ending (current row) or from a row ending
    (deactivation, reassign). AT_RISK is set (and cleared) only by a Lead or
    Admin; nothing sets it automatically.
    """
    ACTIVE = "ACTIVE"
    AT_RISK = "AT_RISK"
    ON_LEAVE = "ON_LEAVE"
    INACTIVE = "INACTIVE"


class InternHistoryEntity(Enum):
    """What an intern_history row points at (entity_type); entity_id is that row's id."""
    MEMBERSHIP = "MEMBERSHIP"  # user_intern_team_link


class InternHistoryAction(Enum):
    """Actions an Admin or Lead takes on an intern, recorded in intern_history."""
    ONBOARDED = "ONBOARDED"
    STATUS_CHANGED = "STATUS_CHANGED"
    LEAD_ADDED = "LEAD_ADDED"
    LEAD_REMOVED = "LEAD_REMOVED"
    DEACTIVATED = "DEACTIVATED"
    REASSIGNED = "REASSIGNED"
    END_DATE_CHANGED = "END_DATE_CHANGED"
    TENURE_ENDED = "TENURE_ENDED"   # by the daily tenure job (actor SYSTEM)


class InternActorRole(Enum):
    """action_by_role in intern_history: the actor's role at the time."""
    ADMIN = "ADMIN"
    LEAD = "LEAD"
    SYSTEM = "SYSTEM"   # cron jobs; action_by is null


# Old name, still used by the guild-based modules (leaderboard, minutes) and
# the code not yet moved to teams. Remove once nothing imports it.
InternGuildStatus = InternStatus

