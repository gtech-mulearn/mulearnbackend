"""Who may see a mentorship session's meeting link.

Session lists and calendars show every session in an IG, campus or company,
but the meeting link is only for the people taking part: the session's
participants (mentors, co-mentors, mentees), its creator, the user who
requested it, and verified Admins. Everyone else gets ``meeting_link: None``.

Views build the context with ``meeting_link_context(request, sessions)`` and
pass it to a serializer that uses ``MeetingLinkPrivacyMixin``. A serializer
used without that context entry is unchanged, so views that only show a
user's own or managed sessions keep working as before.
"""
from db.mentor import MentorshipSessionUserLink
from utils.permission import JWTUtils, has_role
from utils.types import RoleType

CONTEXT_KEY = "visible_meeting_link_ids"


def _norm(value):
    return str(value).strip().lower() if value else ""


def _viewer_id(request):
    """User id of a valid main access token, or None."""
    try:
        _, payload = JWTUtils.is_jwt_authenticated(request)
    except Exception:
        return None
    return payload.get("id") or None


def meeting_link_context(request, sessions):
    """Serializer context entry naming the sessions whose link the caller may see.

    Returns ``{CONTEXT_KEY: None}`` for a verified Admin (every link shown),
    otherwise ``{CONTEXT_KEY: frozenset(session ids)}``, empty for anonymous
    callers. One query for the whole page of sessions.

    Ids are stored normalised (``_norm``): MySQL compares these keys without
    regard to case, so a participant row can hold ``ABC...`` for session
    ``abc...`` (a join through an upper-case URL). Comparing raw strings would
    hide the link from someone who did join.
    """
    if has_role(request, [RoleType.ADMIN.value]):
        return {CONTEXT_KEY: None}

    viewer = _viewer_id(request)
    sessions = list(sessions)
    if not viewer or not sessions:
        return {CONTEXT_KEY: frozenset()}

    me = _norm(viewer)
    visible = {
        _norm(s.id) for s in sessions
        if me in (_norm(getattr(s, "created_by_id", None)), _norm(getattr(s, "requested_by_id", None)))
    }
    visible.update(
        _norm(session_id)
        for session_id in MentorshipSessionUserLink.objects.filter(
            user_id=viewer, session_id__in=[s.id for s in sessions]
        ).values_list("session_id", flat=True)
    )
    return {CONTEXT_KEY: frozenset(visible)}


class MeetingLinkPrivacyMixin:
    """Sets ``meeting_link`` to None for sessions the caller is not part of,
    when the view passed ``meeting_link_context``."""

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if CONTEXT_KEY not in self.context or "meeting_link" not in data:
            return data
        visible = self.context[CONTEXT_KEY]
        if visible is not None and _norm(instance.id) not in visible:
            data["meeting_link"] = None
        return data
