"""
Intern leaderboard, shared by intern/overview/ and intern/leaderboard/.

Ranked by intern karma: the sum of a person's intern_karma_activity_log rows
(verified tasks, daily timesheets, monthly reviews), all time. Ranked: current
team members who hold an intern role and are inside their tenure and ACTIVE or
ON_LEAVE (not INACTIVE, not upcoming or finished). Two queries, whatever the
number of interns.
"""
from django.db.models import Sum

from db.intern import InternKarmaActivityLog, UserInternTeamLink
from db.user import User
from utils.intern_permissions import working_members


def ranked_members():
    """
    Every ranked member, most karma first: a list of dicts with user_id,
    full_name, muid, status (intern_status), team ({id, name, code}), guild
    (deprecated: the team name), karma and rank. No profile_pic: it checks a
    file per person, so add it with with_profile_pics() on the rows you send.
    Ties keep a stable order by name.
    """
    links = list(
        working_members(UserInternTeamLink.objects.select_related('user', 'team'))
        .order_by('user__full_name')
    )
    karma = dict(
        InternKarmaActivityLog.objects.filter(user_id__in=[link.user_id for link in links])
        .values('user_id').annotate(total=Sum('karma')).values_list('user_id', 'total')
    )
    rows = [
        {
            "user_id": link.user_id,
            "full_name": link.user.full_name,
            "muid": link.user.muid,
            # ACTIVE or ON_LEAVE (INACTIVE members are not ranked).
            "status": link.intern_status,
            "team": {"id": link.team.id, "name": link.team.name, "code": link.team.code},
            # Deprecated: the old guild field, now the team name. Kept for existing clients.
            "guild": link.team.name,
            "karma": karma.get(link.user_id) or 0,
        }
        for link in links
    ]
    rows.sort(key=lambda row: row["karma"], reverse=True)  # stable: ties stay in name order
    for rank, row in enumerate(rows, start=1):
        row["rank"] = rank
    return rows


def with_profile_pics(rows):
    """
    Add profile_pic to the given rows, in place, and return them. User.profile_pic
    checks the filesystem, so call this only on the rows being returned.
    """
    for row in rows:
        row["profile_pic"] = User(id=row["user_id"]).profile_pic
    return rows
