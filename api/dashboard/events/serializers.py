"""
Shared serializers for the Events system.
All view modules import from this file.
"""
import re
import uuid
from urllib.parse import urlparse

from django.utils import timezone
from django.utils.text import slugify
from rest_framework import serializers

from db.events import Event, EventConnection, EventInterest, EventLog
from db.task import InterestGroup, TaskList
from db.organization import Organization
from db.user import User
from utils.utils import DateTimeUtils

from .event_image_utils import resolve_event_image_url


# ─────────────────────────────────────────────────────────────
# MINIMAL / NESTED SHAPES
# ─────────────────────────────────────────────────────────────

class MinimalUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'full_name', 'muid', 'profile_pic']


class MinimalIGSerializer(serializers.ModelSerializer):
    cover_media_id = serializers.ReadOnlyField()
    icon_media_id = serializers.ReadOnlyField()
    cover_image = serializers.ReadOnlyField()
    icon_image = serializers.ReadOnlyField()

    class Meta:
        model = InterestGroup
        fields = ['id', 'name', 'cover_media_id', 'icon_media_id', 'cover_image', 'icon_image']


class IGImagesListSerializer(serializers.ListSerializer):
    """
    many=True: load the cover/icon images of every item's IG in one go before
    serializing, instead of two queries per IG. The child serializer names the
    IG field with `ig_field` (e.g. "organiser_ig", "ig").
    """

    def to_representation(self, data):
        items = list(data.all() if hasattr(data, 'all') else data)
        field = self.child.ig_field
        InterestGroup.prefetch_images([
            getattr(item, field) for item in items if getattr(item, f'{field}_id', None)
        ])
        return super().to_representation(items)


def _prefetch_ig_map_images(igs_map, ig):
    """First IG read from igs_map: load images for the whole map at once."""
    if ig is not None and getattr(ig, '_media', None) is None:
        InterestGroup.prefetch_images(list(igs_map.values()))


class MinimalCampusSerializer(serializers.ModelSerializer):
    class Meta:
        model = Organization
        fields = ['id', 'title', 'org_type']


class MinimalCampusIGSerializer(serializers.Serializer):
    """Represents a campus-IG chapter as (org_id, ig_id) pair."""
    org_id = serializers.CharField()
    ig_id = serializers.CharField()
    org_title = serializers.CharField()
    ig_name = serializers.CharField()


# ─────────────────────────────────────────────────────────────
# ORGANISER INFO
# ─────────────────────────────────────────────────────────────

class OrganizerInfoSerializer(serializers.Serializer):
    """Reads organiser fields off the Event model directly."""
    organiser_type = serializers.CharField()
    organiser_ig = serializers.SerializerMethodField()
    organiser_campus = serializers.SerializerMethodField()
    organiser_company = serializers.SerializerMethodField()
    organiser_ci_id = serializers.CharField(allow_null=True, required=False)

    def get_organiser_ig(self, obj):
        if obj.organiser_type in (Event.OrganiserType.GLOBAL_IG, Event.OrganiserType.CAMPUS_IG) and obj.organiser_ig:
            return MinimalIGSerializer(obj.organiser_ig).data
        return None

    def get_organiser_campus(self, obj):
        if obj.organiser_type == Event.OrganiserType.CAMPUS and obj.organiser_org:
            return MinimalCampusSerializer(obj.organiser_org).data
        return None

    def get_organiser_company(self, obj):
        if obj.organiser_type == Event.OrganiserType.COMPANY and obj.organiser_org:
            return MinimalCampusSerializer(obj.organiser_org).data
        return None


# ─────────────────────────────────────────────────────────────
# VENUE
# ─────────────────────────────────────────────────────────────

class EventVenueSerializer(serializers.Serializer):
    """Flattens venue_* fields from the Event model."""
    venue_type = serializers.CharField()
    venue_address = serializers.CharField(allow_null=True, required=False)
    venue_city = serializers.CharField(allow_null=True, required=False)
    venue_maps_url = serializers.URLField(allow_null=True, required=False)
    venue_online_link = serializers.CharField(allow_null=True, required=False)
    venue_platform = serializers.CharField(allow_null=True, required=False)


# ─────────────────────────────────────────────────────────────
# COLLABORATORS
# ─────────────────────────────────────────────────────────────

class EventCollaboratorSerializer(serializers.ModelSerializer):
    entity_detail = serializers.SerializerMethodField()

    class Meta:
        model = EventConnection
        fields = [
            'id', 'entity_type', 'entity_id', 'entity_detail',
            'role_label', 'invite_status', 'rejection_reason',
            'responded_at', 'created_at',
        ]

    def get_entity_detail(self, obj):
        try:
            igs_map = self.context.get('igs_map')
            orgs_map = self.context.get('orgs_map')

            if obj.entity_type == EventConnection.EntityType.COLLAB_IG:
                if igs_map is not None:
                    ig = igs_map.get(str(obj.entity_id))
                    _prefetch_ig_map_images(igs_map, ig)
                else:
                    ig = InterestGroup.objects.filter(id=obj.entity_id).first()
                return MinimalIGSerializer(ig).data if ig else None
            elif obj.entity_type in (
                EventConnection.EntityType.COLLAB_CAMPUS,
                EventConnection.EntityType.COLLAB_COMPANY,
            ):
                if orgs_map is not None:
                    org = orgs_map.get(str(obj.entity_id))
                else:
                    org = Organization.objects.filter(id=obj.entity_id).first()
                return MinimalCampusSerializer(org).data if org else None
            elif obj.entity_type == EventConnection.EntityType.COLLAB_CAMPUS_IG:
                return {'campus_ig_id': obj.entity_id}
        except Exception:
            return None
        return None


class MyEventInviteSerializer(EventCollaboratorSerializer):
    event_id = serializers.CharField(source='event.id', read_only=True)
    event_title = serializers.CharField(source='event.title', read_only=True)
    event_start_datetime = serializers.DateTimeField(source='event.start_datetime', read_only=True)
    event_cover_image = serializers.SerializerMethodField()

    class Meta(EventCollaboratorSerializer.Meta):
        fields = EventCollaboratorSerializer.Meta.fields + [
            'event_id', 'event_title', 'event_start_datetime', 'event_cover_image'
        ]

    def get_event_cover_image(self, obj):
        ev = getattr(obj, 'event', None)
        if not ev:
            return None
        return resolve_event_image_url(ev.cover_image, self.context.get('request'))



# ─────────────────────────────────────────────────────────────
# CO-OWNERS
# ─────────────────────────────────────────────────────────────

class EventCoOwnerSerializer(serializers.ModelSerializer):
    user = serializers.SerializerMethodField()
    added_by = serializers.SerializerMethodField()
    added_at = serializers.DateTimeField(source='created_at')

    class Meta:
        model = EventConnection
        fields = ['id', 'entity_id', 'user', 'added_by', 'added_at']

    def get_user(self, obj):
        users_map = self.context.get('users_map')
        if users_map is not None:
            user = users_map.get(str(obj.entity_id))
        else:
            user = User.objects.filter(id=obj.entity_id).first()
        return MinimalUserSerializer(user).data if user else None

    def get_added_by(self, obj):
        return MinimalUserSerializer(obj.created_by).data


# ─────────────────────────────────────────────────────────────
# LINKED TASKS
# ─────────────────────────────────────────────────────────────

class LinkedTaskSerializer(serializers.ModelSerializer):
    ig = MinimalIGSerializer(read_only=True)
    ig_field = 'ig'

    class Meta:
        model = TaskList
        list_serializer_class = IGImagesListSerializer
        fields = [
            'id', 'title', 'description', 'hashtag',
            'karma', 'bonus_time', 'bonus_karma', 'active', 'ig',
        ]


# ─────────────────────────────────────────────────────────────
# EVENT TASK MANAGEMENT  (full CRUD serializers)
# ─────────────────────────────────────────────────────────────

class EventTaskSerializer(serializers.ModelSerializer):
    """Read serializer for event-linked tasks (list + detail responses)."""
    type = serializers.SerializerMethodField()
    ig = MinimalIGSerializer(read_only=True)
    level = serializers.SerializerMethodField()
    channel = serializers.CharField(source='channel.name', default=None)
    org = serializers.CharField(source='org.title', default=None)
    created_by = MinimalUserSerializer(read_only=True)
    ig_field = 'ig'

    class Meta:
        model = TaskList
        list_serializer_class = IGImagesListSerializer
        fields = [
            'id', 'hashtag', 'title', 'description', 'karma',
            'approval_status', 'active', 'type', 'ig', 'level',
            'channel', 'org', 'variable_karma', 'usage_count',
            'bonus_time', 'bonus_karma',
            'created_by', 'created_at', 'updated_at',
        ]

    def get_type(self, obj):
        if obj.type:
            return {'id': str(obj.type.id), 'title': obj.type.title}
        return None

    def get_level(self, obj):
        if obj.level:
            return {'id': str(obj.level.id), 'name': obj.level.name}
        return None


class EventTaskWriteSerializer(serializers.ModelSerializer):
    """Write serializer for creating/updating event-linked tasks."""

    class Meta:
        model = TaskList
        fields = [
            'hashtag', 'title', 'description', 'karma',
            'type', 'ig', 'level', 'org', 'bonus_time',
        ]
        extra_kwargs = {
            'hashtag': {'required': True},
            'title': {'required': True},
            'type': {'required': True},
            'description': {'required': False, 'allow_blank': True},
            'karma': {'required': False},
            'ig': {'required': False, 'allow_null': True},
            'level': {'required': False, 'allow_null': True},
            'org': {'required': False, 'allow_null': True},
            'bonus_time': {'required': False, 'allow_null': True},
        }


# ─────────────────────────────────────────────────────────────
# EVENT LIST ITEM  (lean — for paginated feeds)
# ─────────────────────────────────────────────────────────────

class EventListItemSerializer(serializers.ModelSerializer):
    organizer = OrganizerInfoSerializer(source='*')
    venue = EventVenueSerializer(source='*')
    viewer_interest_status = serializers.SerializerMethodField()
    cover_image = serializers.SerializerMethodField()
    category_name = serializers.CharField(source='category.name', allow_null=True, read_only=True)
    category_id   = serializers.CharField(source='category.id',   allow_null=True, read_only=True)
    ig_field = 'organiser_ig'

    class Meta:
        model = Event
        list_serializer_class = IGImagesListSerializer
        fields = [
            'id', 'title', 'slug', 'cover_image',
            'status', 'scope', 'event_scope', 'event_type', 'start_datetime', 'end_datetime',
            'venue', 'organizer', 'is_featured', 'is_collaboration',
            'interest_count', 'min_karma', 'tags', 'user_limit',
            'category_id', 'category_name', 'viewer_interest_status',
        ]

    def get_cover_image(self, obj):
        return resolve_event_image_url(obj.cover_image, self.context.get('request'))

    def get_viewer_interest_status(self, obj):
        user_id = self.context.get('user_id')
        if not user_id:
            return None
        # Use queryset annotation when available (avoids N+1 per list item);
        # fall back to a direct query if the annotation is not present (e.g. detail view).
        if hasattr(obj, 'viewer_interested'):
            return 'interested' if obj.viewer_interested else 'none'
        exists = EventInterest.objects.filter(event=obj, user_id=user_id).exists()
        return 'interested' if exists else 'none'


class PublicEventListItemSerializer(EventListItemSerializer):
    """List item for fully anonymous callers (/api/v1/public/events/ and
    /featured/). Same rule as PublicEventDetailSerializer: the online link is
    only shown when an anonymous viewer could register, i.e. a global event
    with no karma gate."""

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not public_viewer_can_access(instance) and isinstance(data.get('venue'), dict):
            data['venue']['venue_online_link'] = None
        return data


def public_viewer_can_access(event):
    """What an anonymous viewer may see of an event's joining details."""
    return event.scope == Event.Scope.GLOBAL and not event.min_karma


class EventCalendarItemSerializer(serializers.ModelSerializer):
    start = serializers.DateTimeField(source='start_datetime', read_only=True)
    end = serializers.DateTimeField(source='end_datetime', read_only=True)
    category_name = serializers.CharField(source='category.name', allow_null=True, read_only=True)
    organiser_name = serializers.SerializerMethodField()

    class Meta:
        model = Event
        fields = [
            'id', 'title', 'slug', 'status', 'start', 'end',
            'venue_type', 'organiser_name', 'category_name', 'is_featured',
        ]

    def get_organiser_name(self, obj):
        if obj.organiser_type in [Event.OrganiserType.CAMPUS, Event.OrganiserType.COMPANY]:
            return obj.organiser_org.title if obj.organiser_org else "muLearn"
        elif obj.organiser_type in [Event.OrganiserType.GLOBAL_IG, Event.OrganiserType.CAMPUS_IG]:
            return obj.organiser_ig.name if obj.organiser_ig else "muLearn"
        return "muLearn"


# ─────────────────────────────────────────────────────────────
# EVENT DETAIL  (full — for detail page)
# ─────────────────────────────────────────────────────────────

class EventDetailSerializer(serializers.ModelSerializer):
    organizer = OrganizerInfoSerializer(source='*')
    venue = EventVenueSerializer(source='*')
    collaborators = serializers.SerializerMethodField()
    co_owners = serializers.SerializerMethodField()
    linked_tasks = serializers.SerializerMethodField()
    created_by = MinimalUserSerializer(read_only=True)
    updated_by = MinimalUserSerializer(read_only=True)
    viewer_interest_status = serializers.SerializerMethodField()
    viewer_can_access_registration = serializers.SerializerMethodField()
    viewer_access_blocked_reason = serializers.SerializerMethodField()
    cover_image = serializers.SerializerMethodField()
    banner_image = serializers.SerializerMethodField()
    category_name = serializers.CharField(source='category.name', allow_null=True, read_only=True)
    category_id   = serializers.CharField(source='category.id',   allow_null=True, read_only=True)
    scope_org = MinimalCampusSerializer(read_only=True, allow_null=True)
    scope_ig = MinimalIGSerializer(read_only=True, allow_null=True)

    class Meta:
        model = Event
        fields = [
            'id', 'title', 'slug', 'description',
            'cover_image', 'banner_image', 'category_id', 'category_name',
            'status', 'scope', 'event_scope', 'event_type', 'scope_org', 'scope_ig', 'scope_ci_id',
            'organizer', 'venue',
            'start_datetime', 'end_datetime',
            'registration_url', 'registration_deadline', 'min_karma',
            'is_featured', 'is_collaboration', 'interest_count',
            'tags', 'user_limit',
            'linked_tasks', 'co_owners', 'collaborators',
            'viewer_interest_status',
            'viewer_can_access_registration',
            'viewer_access_blocked_reason',
            'created_by', 'updated_by', 'created_at', 'updated_at',
        ]

    def get_cover_image(self, obj):
        return resolve_event_image_url(obj.cover_image, self.context.get('request'))

    def get_banner_image(self, obj):
        return resolve_event_image_url(obj.banner_image, self.context.get('request'))

    def get_collaborators(self, obj):
        is_manage_view = self.context.get('is_manage_view', False)
        qs = obj.connections.filter(
            entity_type__in=EventConnection.COLLABORATOR_TYPES
        )
        if not is_manage_view:
            # Public view: only accepted collaborators
            qs = qs.filter(invite_status=EventConnection.InviteStatus.ACCEPTED)
        collabs = list(qs)
        ig_ids = [c.entity_id for c in collabs if c.entity_type == EventConnection.EntityType.COLLAB_IG]
        org_ids = [c.entity_id for c in collabs if c.entity_type in (EventConnection.EntityType.COLLAB_CAMPUS, EventConnection.EntityType.COLLAB_COMPANY)]

        igs = {str(ig.id): ig for ig in InterestGroup.objects.filter(id__in=ig_ids)}
        orgs = {str(org.id): org for org in Organization.objects.filter(id__in=org_ids)}

        return EventCollaboratorSerializer(
            collabs, many=True,
            context={**self.context, 'igs_map': igs, 'orgs_map': orgs}
        ).data

    def get_co_owners(self, obj):
        qs = obj.connections.filter(entity_type=EventConnection.EntityType.CO_OWNER).select_related('created_by')
        co_owners = list(qs)
        user_ids = [c.entity_id for c in co_owners]
        users = {str(u.id): u for u in User.objects.filter(id__in=user_ids)}
        return EventCoOwnerSerializer(
            co_owners, many=True,
            context={**self.context, 'users_map': users}
        ).data

    def get_linked_tasks(self, obj):
        # Use event_fk_id (raw UUID) to avoid Django's FK type-check
        # which rejects a new `Event` object where old `Events` is expected.
        # prefetch the IG (one query) instead of one per task; prefetch, not
        # select_related, so the unordered task query and its order stay as is.
        tasks = TaskList.objects.filter(event_fk_id=obj.id, is_deleted=False).prefetch_related('ig')
        return LinkedTaskSerializer(tasks, many=True).data

    def _get_viewer_info(self, obj):
        """Returns (user_id, viewer_karma). Cached per serializer call."""
        if hasattr(self, '_viewer_info_cache'):
            return self._viewer_info_cache
        user_id = self.context.get('user_id')
        if not user_id:
            self._viewer_info_cache = (None, None)
            return self._viewer_info_cache
        try:
            from db.task import Wallet
            wallet = Wallet.objects.filter(user_id=user_id).first()
            karma = wallet.karma if wallet else 0
        except Exception:
            karma = 0
        self._viewer_info_cache = (user_id, karma)
        return self._viewer_info_cache

    def get_viewer_interest_status(self, obj):
        user_id, _ = self._get_viewer_info(obj)
        if not user_id:
            return None
        if hasattr(obj, 'viewer_interested'):
            return 'interested' if obj.viewer_interested else 'none'
        exists = EventInterest.objects.filter(event=obj, user_id=user_id).exists()
        return 'interested' if exists else 'none'

    def get_viewer_can_access_registration(self, obj):
        user_id, karma = self._get_viewer_info(obj)
        if not user_id:
            # Unauthenticated: only global events with no karma gate
            return obj.scope == Event.Scope.GLOBAL and not obj.min_karma
        if obj.status in (Event.Status.CANCELLED, Event.Status.COMPLETED, Event.Status.DRAFT):
            return False
        if obj.min_karma and karma < obj.min_karma:
            return False
        return True

    def get_viewer_access_blocked_reason(self, obj):
        user_id, karma = self._get_viewer_info(obj)
        if obj.status == Event.Status.CANCELLED:
            return 'This event has been cancelled.'
        if obj.status == Event.Status.COMPLETED:
            return 'This event has already completed.'
        if obj.status == Event.Status.DRAFT:
            return 'This event is not yet published.'
        if obj.min_karma and user_id and karma < obj.min_karma:
            return f'Requires {obj.min_karma:,} karma. You have {karma:,}.'
        return None


class PublicEventDetailSerializer(EventDetailSerializer):
    """
    Detail serializer for fully anonymous callers (GET /api/v1/public/events/<id>/).

    Drops ``created_by``/``updated_by``/``co_owners`` from EventDetailSerializer —
    those expose internal user PII (id, full_name, muid, profile_pic) that has
    always required a valid JWT to reach via the dashboard EventDetailAPI.
    """

    class Meta(EventDetailSerializer.Meta):
        fields = [
            f for f in EventDetailSerializer.Meta.fields
            if f not in ('created_by', 'updated_by', 'co_owners')
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not data.get('viewer_can_access_registration'):
            data['registration_url'] = None
            if isinstance(data.get('venue'), dict):
                data['venue']['venue_online_link'] = None
        return data


# ─────────────────────────────────────────────────────────────
# EVENT WRITE  (create / update input)
# ─────────────────────────────────────────────────────────────

# http(s) only, followed by the '//' of a hierarchical URL. The '//' matters:
# without it 'localhost:3000/x' would read as scheme 'localhost' and be waved
# through as complete when it is not. Restricted to http/https rather than
# any RFC 3986 scheme -- these values get rendered back as clickable links,
# so accepting e.g. 'javascript://' would let a stored value execute script
# in a client that renders it as an href.
_URL_SCHEME_RE = re.compile(r'^https?://', re.IGNORECASE)


def _require_full_url(value, example):
    """Reject a link that is missing its scheme.

    'mulearn.org/register' is the common slip: it stores fine, then renders
    as a path relative to whatever page shows it, so the link is silently
    dead. The value is returned untouched — the message says what to fix
    rather than rewriting what someone typed.
    """
    if not value:
        return value

    candidate = value.strip()
    if not _URL_SCHEME_RE.match(candidate) or not urlparse(candidate).netloc:
        raise serializers.ValidationError(
            f'Enter a full link starting with https:// (e.g. {example}).'
        )
    return value


# Any RFC 3986 scheme prefix, not just http(s) -- used only to tell "no scheme
# at all" apart from "an actual (possibly unsafe) scheme" below.
_ANY_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*://')


def _is_grandfatherable(value):
    """Whether an unchanged stored value may skip re-validation.

    Only a legacy value with *no* scheme at all (e.g. 'mulearn.org/register',
    saved before this field was validated) is exempt -- it's inert, just a
    dead link. A value that carries an actual non-http(s) scheme (e.g. a
    stored 'javascript://...') must never be grandfathered: leaving it alone
    because it "didn't change" is exactly how a stored-XSS link would survive
    every future edit indefinitely.
    """
    if not value:
        return True
    return not _ANY_SCHEME_RE.match(value.strip())


class EventWriteSerializer(serializers.ModelSerializer):
    """Input serializer for POST /manage/ and PUT/PATCH /manage/<id>/."""

    class Meta:
        model = Event
        fields = [
            'title', 'description', 'cover_image', 'banner_image', 'category',
            'start_datetime', 'end_datetime',
            'registration_url', 'registration_deadline', 'min_karma',
            'venue_type', 'venue_address', 'venue_city',
            'venue_maps_url', 'venue_online_link', 'venue_platform',
            'scope', 'scope_org', 'scope_ig', 'scope_ci_id',
            'organiser_type', 'organiser_ig', 'organiser_org', 'organiser_ci_id',
            'is_collaboration', 'is_featured', 'tags', 'user_limit',
            'event_scope', 'event_type',
        ]
        extra_kwargs = {
            'description': {'required': False, 'allow_null': True},
            'cover_image': {'required': False, 'allow_null': True},
            'banner_image': {'required': False, 'allow_null': True},
            'category': {'required': False, 'allow_null': True},
            'registration_url': {'required': False, 'allow_null': True},
            'registration_deadline': {'required': False, 'allow_null': True},
            'min_karma': {'required': False, 'allow_null': True},
            'venue_address': {'required': False, 'allow_null': True},
            'venue_city': {'required': False, 'allow_null': True},
            'venue_maps_url': {'required': False, 'allow_null': True},
            'venue_online_link': {'required': False, 'allow_null': True},
            'venue_platform': {'required': False, 'allow_null': True},
            'scope_org': {'required': False, 'allow_null': True},
            'scope_ig': {'required': False, 'allow_null': True},
            'scope_ci_id': {'required': False, 'allow_null': True},
            'organiser_ig': {'required': False, 'allow_null': True},
            'organiser_org': {'required': False, 'allow_null': True},
            'organiser_ci_id': {'required': False, 'allow_null': True},
            'is_collaboration': {'required': False},
            'is_featured': {'required': False},
            'tags': {'required': False, 'allow_null': True},
            'user_limit': {'required': False},
            # event_scope is required on create; on PATCH it is optional
            'event_scope': {'required': False},
            # event_type is optional (defaults to 'others')
            'event_type': {'required': False},
        }

    def validate_registration_url(self, value):
        # A full PUT (or a PATCH that resends the whole form) re-submits
        # fields the user never touched. Grandfather in a value that's
        # unchanged from what's already stored, so pre-existing bad data
        # doesn't block an edit to something unrelated -- only a value the
        # user is actually setting gets held to the stricter format. See
        # _is_grandfatherable: this never applies to a stored unsafe scheme.
        if self.instance and value == self.instance.registration_url and _is_grandfatherable(value):
            return value
        return _require_full_url(value, 'https://mulearn.org/register')

    def validate_venue_online_link(self, value):
        if self.instance and value == self.instance.venue_online_link and _is_grandfatherable(value):
            return value
        return _require_full_url(value, 'https://meet.google.com/abc-defg-hij')

    def validate_venue_maps_url(self, value):
        """Ensure venue_maps_url is a valid Google Maps URL when provided."""
        if not value:
            return value

        _require_full_url(value, 'https://maps.google.com/...')
        parsed = urlparse(value.strip())

        # Only accept recognised Google Maps hostnames
        # Allowed patterns:
        #   maps.google.*         (e.g. maps.google.com, maps.google.co.in)
        #   www.google.*/maps     (path must start with /maps)
        #   google.*/maps         (path must start with /maps)
        #   goo.gl                (Google shortlink)
        host = parsed.netloc.lower().removeprefix('www.')
        path = parsed.path.lower()

        google_maps_hosts = re.compile(
            r'^maps\.google\.(?:com|co\.[a-z]{2})$'    # maps.google.com, maps.google.co.in
            r'|^google\.(?:com|co\.[a-z]{2})$'         # google.com (needs /maps path)
            r'|^goo\.gl$'                              # goo.gl shortlinks
        )

        if not google_maps_hosts.match(host):
            raise serializers.ValidationError(
                'Only Google Maps URLs are accepted '
                '(e.g. https://maps.google.com/... or https://goo.gl/maps/...).'
            )

        # If host is google.* (not maps.google.*), path must start with /maps
        if re.match(r'^google\.(?:com|co\.[a-z]{2})$', host) and not path.startswith('/maps'):
            raise serializers.ValidationError(
                'Only Google Maps URLs are accepted '
                '(e.g. https://www.google.com/maps/...).'
            )

        return value

    def validate_category(self, value):
        """Ensure the provided Category belongs to the event entity type."""
        if value is None:
            return value
        from db.task import Category as CategoryModel
        # Re-fetch to confirm this category exists and is scoped to events
        cat = CategoryModel.objects.filter(
            id=value.id,
            entity_type=CategoryModel.EntityType.EVENT,
        ).first()
        if not cat:
            raise serializers.ValidationError(
                'Invalid category: must be an event category. '
                'Use GET /events/meta/categories/ to list valid options.'
            )
        return value

    def validate(self, attrs):
        start = attrs.get('start_datetime')
        end = attrs.get('end_datetime')

        # In a partial update (PATCH), if only one is provided, compare against the existing instance
        if self.instance:
            if not start:
                start = self.instance.start_datetime
            if not end:
                end = self.instance.end_datetime

        if start and end:
            # End date must not be before the start date
            if end.date() < start.date():
                raise serializers.ValidationError(
                    {'end_datetime': 'End date cannot be before the start date.'}
                )
            # For same-day events, end time must be strictly after start time
            if end.date() == start.date() and end <= start:
                raise serializers.ValidationError(
                    {'end_datetime': 'For same-day events, end time must be after start time.'}
                )

        # event_scope is required on creation (POST), optional on PATCH
        if not self.instance and not attrs.get('event_scope'):
            raise serializers.ValidationError(
                {'event_scope': 'This field is required. Allowed values: maker, coder, manager, creative.'}
            )

        # Validate event_scope value against the allowed enum choices
        event_scope = attrs.get('event_scope')
        if event_scope and event_scope not in Event.EventScope.values:
            raise serializers.ValidationError(
                {'event_scope': f'Invalid value. Allowed: {", ".join(Event.EventScope.values)}.'}
            )

        # Enforce Campus Scope Ownership Validation
        organiser_type = attrs.get('organiser_type', self.instance.organiser_type if self.instance else None)
        scope = attrs.get('scope', self.instance.scope if self.instance else None)
        
        if organiser_type == Event.OrganiserType.CAMPUS and scope == Event.Scope.CAMPUS:
            organiser_org = attrs.get('organiser_org', self.instance.organiser_org if self.instance else None)
            scope_org = attrs.get('scope_org', self.instance.scope_org if self.instance else None)
            
            if scope_org != organiser_org:
                raise serializers.ValidationError(
                    {'scope_org': "Campus scoped events can only target the organiser's own campus."}
                )

        return attrs

    def _generate_unique_slug(self, title):
        base = slugify(title)
        slug = base
        counter = 1
        while Event.objects.filter(slug=slug).exists():
            slug = f'{base}-{counter}'
            counter += 1
        return slug

    def create(self, validated_data):
        user_id = self.context['user_id']
        validated_data['id'] = str(uuid.uuid4())
        validated_data['slug'] = self._generate_unique_slug(validated_data['title'])
        validated_data['created_by_id'] = user_id
        validated_data['updated_by_id'] = user_id
        return Event.objects.create(**validated_data)

    def update(self, instance, validated_data):
        from .event_logger import build_diff, log_event_action

        user_id = self.context['user_id']

        # Capture diff BEFORE applying changes so we have old values
        changes = build_diff(instance, validated_data)

        if 'title' in validated_data and validated_data['title'] != instance.title:
            validated_data['slug'] = self._generate_unique_slug(validated_data['title'])

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.updated_by_id = user_id
        instance.save()

        # Write structured audit log (only if something actually changed)
        if changes:
            log_event_action(
                event=instance,
                user_id=user_id,
                action=EventLog.Action.UPDATED,
                changes=changes,
            )
        return instance


# ─────────────────────────────────────────────────────────────
# EDIT HISTORY (manage detail view)
# ─────────────────────────────────────────────────────────────

class EventLogSerializer(serializers.ModelSerializer):
    edited_by = MinimalUserSerializer(read_only=True)
    action    = serializers.SerializerMethodField()
    summary   = serializers.SerializerMethodField()
    changes   = serializers.SerializerMethodField()
    details   = serializers.SerializerMethodField()

    class Meta:
        model = EventLog
        fields = ['id', 'action', 'edited_by', 'summary', 'changes', 'details', 'edited_at']

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _cf(self, obj):
        """Always return changed_fields as a dict (handles legacy list rows)."""
        cf = obj.changed_fields
        return cf if isinstance(cf, dict) else {}

    def get_action(self, obj):
        return self._cf(obj).get('action', 'event_updated')

    def get_changes(self, obj):
        return self._cf(obj).get('changes', {})

    def get_details(self, obj):
        return self._cf(obj).get('details', None)

    def get_summary(self, obj):
        action  = self.get_action(obj)
        changes = self.get_changes(obj)
        details = self.get_details(obj) or {}

        ACTION_SUMMARIES = {
            'event_created':         lambda c, d: 'Event created',
            'event_updated':         lambda c, d: f"Updated: {', '.join(c.keys())}" if c else 'Event updated',
            'event_published':       lambda c, d: f"Event submitted for approval → {d.get('new_status', '')}".rstrip(' →'),
            'event_cancelled':       lambda c, d: 'Event cancelled',
            'event_approved':        lambda c, d: f"Event approved → {c.get('Status', {}).get('to', '')}".rstrip(' →'),
            'event_rejected':        lambda c, d: f"Event rejected — {d.get('reason', 'no reason given')}",
            'event_featured':        lambda c, d: 'Event marked as featured',
            'event_unfeatured':      lambda c, d: 'Event removed from featured',
            'co_owner_added':        lambda c, d: f"Co-owner added: {d.get('name', '')}".rstrip(': '),
            'co_owner_removed':      lambda c, d: f"Co-owner removed: {d.get('name', '')}".rstrip(': '),
            'collaborator_invited':  lambda c, d: f"{d.get('entity_type', 'Collaborator')} invited: {d.get('name', '')}".rstrip(': '),
            'collaborator_accepted': lambda c, d: f"{d.get('entity_type', 'Collaborator')} accepted the invite: {d.get('name', '')}".rstrip(': '),
            'collaborator_rejected': lambda c, d: f"{d.get('entity_type', 'Collaborator')} rejected the invite: {d.get('name', '')} — {d.get('reason', '')}".rstrip(' —: '),
            'collaborator_removed':  lambda c, d: f"{d.get('entity_type', 'Collaborator')} removed: {d.get('name', '')}".rstrip(': '),
        }
        fn = ACTION_SUMMARIES.get(action)
        return fn(changes, details) if fn else action.replace('_', ' ').title()


# ─────────────────────────────────────────────────────────────
# HELPERS (used inside views — not serializers)
# ─────────────────────────────────────────────────────────────

def get_live_events():
    """Base queryset: non-deleted events."""
    return Event.objects.filter(deleted_at__isnull=True)


def get_active_events():
    """
    Non-deleted events that are published/ongoing AND haven't ended yet.

    Use this — not get_live_events() plus a hand-written status/end_datetime
    filter — for any "browse events" feed. The daily status-transition cron
    (mu_celery/event_cron.py) only flips ONGOING -> COMPLETED once a day, so
    `status` alone can lag up to ~24h behind an event's real end time; every
    feed that should never show an ended event needs the live end_datetime
    check too, not just the status filter.
    """
    return get_live_events().filter(
        status__in=[Event.Status.PUBLISHED, Event.Status.ONGOING],
        end_datetime__gte=timezone.now(),
    )


def can_manage_event(user_id, event):
    """True if user is creator OR co-owner of this event, OR if it's a company event they belong to."""
    if event.created_by_id == user_id:
        return True
        
    if event.organiser_type == Event.OrganiserType.COMPANY.value and event.organiser_org_id:
        from db.company import Company
        from db.user import MentorScopeGrant
        from api.dashboard.mentor.dash_mentor_helper import has_scope
        from api.dashboard.company.company_views import is_company_owner_or_admin

        # Check if user is the company owner or an accepted co-admin for this org
        company = Company.objects.filter(org_id=event.organiser_org_id, status="verified").first()
        if is_company_owner_or_admin(user_id, company):
            return True

        # Check if user holds an active COMPANY_MENTOR grant for this org
        if has_scope(user_id, MentorScopeGrant.ScopeType.COMPANY_MENTOR, event.organiser_org_id):
            return True

    return EventConnection.objects.filter(
        event=event,
        entity_type=EventConnection.EntityType.CO_OWNER,
        entity_id=user_id,
    ).exists()
