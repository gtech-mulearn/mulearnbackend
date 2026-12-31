"""
Media Content API views.

Exposes CRUD endpoints for the content types backed by the
single ``MediaContent`` model:

  - Office Hours           → /media-content/office-hours/
  - Salt Mango Tree        → /media-content/salt-mango-tree/
  - Inspiration Station    → /media-content/inspiration-station/
  - Grab Your Superpowers  → /media-content/grab-your-superpowers/

Read (GET) endpoints are publicly accessible.
Write (POST / PATCH / DELETE) endpoints require a verified Admin, Associate,
IG Lead, Zonal Campus Lead or District Campus Lead role.

Creating Salt Mango Tree, Inspiration Station or Grab Your Superpowers content
also announces it to every user (in-app and push), but only when the caller
holds the Push Notifications capability (security audit H25). Content editors
without it can still create content; it is just not announced.
"""
import csv
import codecs
import logging
import uuid
from itertools import islice

from django.utils import timezone
from rest_framework.views import APIView

from db.events import MediaContent, IgMediaContentLink
from db.task import InterestGroup
from utils.permission import (
    CustomizePermission,
    JWTUtils,
    RoleRequired,
    request_has_capability,
)
from utils.response import CustomResponse
from utils.types import ManagementType, RoleType
from utils.utils import CommonUtils

from .serializers import (
    OfficeHoursReadSerializer,
    OfficeHoursWriteSerializer,
    SaltMangoTreeReadSerializer,
    SaltMangoTreeWriteSerializer,
    InspirationStationReadSerializer,
    InspirationStationWriteSerializer,
    GrabYourSuperpowersReadSerializer,
    GrabYourSuperpowersWriteSerializer,
)
from api.dashboard.media_content.image_utils import (
    merge_media_write_payload,
    delete_stale_media,
)
from mu_celery.media_content_tasks import fetch_and_attach_poster
from api.notification.service import NotificationService
from api.notification.types import NotificationType
from api.notification.audience import Audience

from drf_spectacular.utils import extend_schema
from utils.public_endpoint import public_endpoint


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────

class PublicGetMixin:
    """
    Mixin to bypass JWT authentication for GET requests.
    """
    def get_authenticators(self):
        if getattr(self, 'request', None) and self.request.method == 'GET':
            return []
        return super().get_authenticators()

def _base_qs(content_type: str):
    """Live (non-deleted) queryset for a given content type."""
    return MediaContent.objects.filter(
        content_type=content_type,
        deleted_at__isnull=True,
    ).order_by('-date', '-created_at')


def _apply_common_filters(qs, request, *, has_zone: bool = False):
    """Apply shared query-param filters to a MediaContent queryset."""
    params = request.query_params
    from datetime import date
    from django.db.models import Q

    # Accepts repeated params (?status=a&status=b) and/or comma-separated
    # values (?status=a,b) — both are normalized into one status list.
    raw_statuses = params.getlist('status')
    statuses = {
        s.strip().lower()
        for raw in raw_statuses
        for s in raw.split(',')
        if s.strip()
    }

    if statuses:
        status_q = Q()
        if 'upcoming' in statuses:
            status_q |= Q(date__gt=date.today())
        if 'ongoing' in statuses:
            status_q |= Q(date=date.today())
        if 'completed' in statuses:
            status_q |= Q(date__lt=date.today())
        if status_q:
            qs = qs.filter(status_q)

    if has_zone:
        if zone := params.get('zone'):
            qs = qs.filter(zone=zone)

    return qs


def _ig_names_map_for_records(records):
    """Batch-resolve every IgMediaContentLink id referenced by `records`
    (Office Hours) into one {link_id: interest_group_name} map with a single
    query, instead of one query per record via the read serializer."""
    all_link_ids = {
        link_id
        for record in records
        for link_id in (record.interest_groups or [])
    }
    if not all_link_ids:
        return {}
    links = IgMediaContentLink.objects.filter(
        id__in=all_link_ids
    ).select_related('interest_group')
    return {link.id: link.interest_group.name for link in links}


def _sync_ig_links(record, ig_ids, *, is_new=False):
    """Replace all IgMediaContentLink rows for `record` with one per id in
    `ig_ids`, and return the new link ids (to store on record.interest_groups).
    `is_new=True` skips the delete step for a just-created record, which
    cannot have any existing links yet — avoids a guaranteed-no-op DELETE
    query on every create (including per-row on CSV bulk import).
    """
    if not is_new:
        record.ig_links.all().delete()
    ig_ids = ig_ids or []
    links = IgMediaContentLink.objects.bulk_create([
        IgMediaContentLink(
            id=str(uuid.uuid4()),
            media_content=record,
            interest_group_id=ig_id,
        )
        for ig_id in ig_ids
    ])
    return [link.id for link in links]


security_log = logging.getLogger("security")

# Content types whose announcement goes to every user (Audience.all()).
GLOBAL_ANNOUNCEMENT_TYPES = frozenset({
    MediaContent.ContentType.SALT_MANGO_TREE,
    MediaContent.ContentType.INSPIRATION_STATION,
    MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS,
})

# Most data rows one CSV bulk import may hold. Each row can become one
# announcement, so an uncapped file is an uncapped notification flood.
MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS = 200

ANNOUNCEMENT_SKIPPED_NOTE = (
    " It was not announced to all users: that needs the Push Notifications permission."
)


def _can_announce_globally(request) -> bool:
    """True when the caller may notify every user: a verified Admin, or a user
    or verified role granted Push Notifications in dynamic management."""
    return request_has_capability(request, ManagementType.PUSH_NOTIFICATIONS.value)


def _notify_new_media_content(record, actor_id, link_ids=None, *, can_announce_globally=False):
    """
    Announce a newly created MediaContent record. Shared by all 4 single-
    create views and the bulk CSV importer, so every producer of a new
    session/episode notifies the same way. Office Hours resolves to its
    tagged IG's learners; the other 3 shows go global (campus/zone kept as
    descriptive text only — see notification_docs/MediaContent_Notification_Table.md
    for why: campus is free text, not a real FK, so there's no audience to
    resolve without a schema change).

    A global announcement is sent only when `can_announce_globally` is True
    (the caller holds Push Notifications). It defaults to False, so a caller
    that forgets to check never notifies everyone. Returns True when a
    notification was dispatched.
    """
    content_type = record.content_type
    if content_type in GLOBAL_ANNOUNCEMENT_TYPES and not can_announce_globally:
        security_log.info(
            "media_content_announcement_skipped content_type=%s record_id=%s user_id=%s",
            content_type, record.id, actor_id,
        )
        return False
    if content_type == MediaContent.ContentType.OFFICE_HOURS:
        NotificationService.dispatch(
            notif_type = NotificationType.OFFICE_HOURS_ANNOUNCED,
            audience   = Audience.ig_via_media_content_links(link_ids or []),
            context    = {"title": record.title, "performer": record.performer or "TBA"},
            entity_id  = str(record.id),
            occurrence = "1",
            actor_id   = actor_id,
        )
    elif content_type == MediaContent.ContentType.SALT_MANGO_TREE:
        NotificationService.dispatch(
            notif_type = NotificationType.SALT_MANGO_TREE_ANNOUNCED,
            audience   = Audience.all(),
            context    = {"title": record.title, "campus": record.campus or "your campus"},
            entity_id  = str(record.id),
            occurrence = "1",
            actor_id   = actor_id,
        )
    elif content_type == MediaContent.ContentType.INSPIRATION_STATION:
        NotificationService.dispatch(
            notif_type = NotificationType.INSPIRATION_STATION_ANNOUNCED,
            audience   = Audience.all(),
            context    = {"title": record.title, "campus": record.campus or "your campus"},
            entity_id  = str(record.id),
            occurrence = "1",
            actor_id   = actor_id,
        )
    elif content_type == MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS:
        NotificationService.dispatch(
            notif_type = NotificationType.GRAB_YOUR_SUPERPOWERS_ANNOUNCED,
            audience   = Audience.all(),
            context    = {
                "title": record.title,
                "campus": record.campus or "your campus",
                "performer": record.performer or "TBA",
            },
            entity_id  = str(record.id),
            occurrence = "1",
            actor_id   = actor_id,
        )
    else:
        return False
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Office Hours
# ─────────────────────────────────────────────────────────────────────────────





@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class OfficeHoursListCreateAPI(PublicGetMixin, APIView):
    """
    GET  /media-content/office-hours/  — Public paginated list of sessions.
    POST /media-content/office-hours/  — Create a session (Admin only).
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Media Content - Office Hours'])
    def get(self, request):
        qs = _base_qs(MediaContent.ContentType.OFFICE_HOURS)
        qs = _apply_common_filters(qs, request, has_zone=False)

        paginated = CommonUtils.get_paginated_queryset(
            qs, request,
            search_fields=['title', 'performer', 'description'],
            sort_fields={
                'date': 'date',
                'created_at': 'created_at',
            },
        )

        records = list(paginated['queryset'])
        serializer = OfficeHoursReadSerializer(
            records, many=True,
            context={'request': request, 'ig_names_map': _ig_names_map_for_records(records)},
        )
        return CustomResponse().paginated_response(
            data=serializer.data,
            pagination=paginated['pagination'],
        )


    @extend_schema(tags=['Media Content - Office Hours'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        payload, merge_error, pending_urls = merge_media_write_payload(
            request, partial=False, skip_remote_fetch=True
        )
        if merge_error:
            return CustomResponse(
                general_message=merge_error,
            ).get_failure_response()

        serializer = OfficeHoursWriteSerializer(data=payload)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        data = serializer.validated_data
        ig_ids = data.pop('interest_groups', None)
        record = MediaContent.objects.create(
            id=str(uuid.uuid4()),
            created_by_id=user_id,
            updated_by_id=user_id,
            **data,
        )

        link_ids = _sync_ig_links(record, ig_ids, is_new=True)
        record.interest_groups = link_ids
        record.save(update_fields=['interest_groups'])

        for field, (raw_url, subdir) in pending_urls.items():
            fetch_and_attach_poster.delay(record.id, raw_url, subdir, field)

        _notify_new_media_content(record, user_id, link_ids)

        return CustomResponse(
            general_message='Office Hours session created successfully.',
            response=OfficeHoursReadSerializer(record, context={'request': request}).data,
        ).get_success_response()


@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class OfficeHoursDetailAPI(PublicGetMixin, APIView):
    """
    GET    /media-content/office-hours/<record_id>/  — Public session detail.
    PATCH  /media-content/office-hours/<record_id>/  — Partial update (Admin only).
    DELETE /media-content/office-hours/<record_id>/  — Soft-delete (Admin only).
    """
    authentication_classes = [CustomizePermission]

    def _get_record(self, record_id):
        return MediaContent.objects.filter(
            id=record_id,
            content_type=MediaContent.ContentType.OFFICE_HOURS,
            deleted_at__isnull=True,
        ).first()

    @extend_schema(tags=['Media Content - Office Hours'])
    def get(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Office Hours session not found.'
            ).get_failure_response()

        serializer = OfficeHoursReadSerializer(record, context={'request': request})
        return CustomResponse(
            general_message='Office Hours session retrieved.',
            response=serializer.data,
        ).get_success_response()


    @extend_schema(tags=['Media Content - Office Hours'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def patch(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Office Hours session not found.'
            ).get_failure_response()

        payload, merge_error, pending_urls = merge_media_write_payload(
            request, partial=True, skip_remote_fetch=True
        )
        if merge_error:
            return CustomResponse(
                general_message=merge_error,
            ).get_failure_response()

        serializer = OfficeHoursWriteSerializer(data=payload, partial=True)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        user_id = JWTUtils.fetch_user_id(request)
        data = serializer.validated_data
        data.pop('content_type', None)  # never allow overriding the discriminator

        if 'interest_groups' in data:
            ig_ids = data.pop('interest_groups')
            data['interest_groups'] = _sync_ig_links(record, ig_ids)

        old_poster = record.poster_thumbnail
        for attr, value in data.items():
            setattr(record, attr, value)
        record.updated_by_id = user_id
        record.save()

        # Only delete the old file when its replacement is already in hand
        # (i.e. the field was resolved synchronously via a direct upload or
        # an already-relative path).  For deferred URL fields the old path is
        # forwarded to the Celery task, which removes it *after* the new file
        # is confirmed written — preventing unrecoverable data loss if the
        # task exhausts its retries.
        poster_field_deferred = 'poster_thumbnail' in pending_urls
        if not poster_field_deferred:
            delete_stale_media(old_poster, record.poster_thumbnail)

        for field, (raw_url, subdir) in pending_urls.items():
            field_old_path = old_poster if field == 'poster_thumbnail' else None
            fetch_and_attach_poster.delay(record.id, raw_url, subdir, field, field_old_path)

        return CustomResponse(
            general_message='Office Hours session updated.',
            response=OfficeHoursReadSerializer(record, context={'request': request}).data,
        ).get_success_response()



    @extend_schema(tags=['Media Content - Office Hours'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def delete(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Office Hours session not found.'
            ).get_failure_response()

        record.deleted_at = timezone.now()
        record.updated_by_id = JWTUtils.fetch_user_id(request)
        record.save(update_fields=['deleted_at', 'updated_by_id'])

        return CustomResponse(
            general_message='Office Hours session deleted.'
        ).get_success_response()


# ─────────────────────────────────────────────────────────────────────────────
# Salt Mango Tree
# ─────────────────────────────────────────────────────────────────────────────

@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class SaltMangoTreeListCreateAPI(PublicGetMixin, APIView):
    """
    GET  /media-content/salt-mango-tree/  — Public paginated list of episodes.
    POST /media-content/salt-mango-tree/  — Create an episode (Admin only).
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Media Content - Salt Mango Tree'])
    def get(self, request):
        qs = _base_qs(MediaContent.ContentType.SALT_MANGO_TREE)
        qs = _apply_common_filters(qs, request, has_zone=True)

        paginated = CommonUtils.get_paginated_queryset(
            qs, request,
            search_fields=['title', 'campus', 'description'],
            sort_fields={
                'date': 'date',
                'campus': 'campus',
                'created_at': 'created_at',
            },
        )

        serializer = SaltMangoTreeReadSerializer(paginated['queryset'], many=True)
        return CustomResponse().paginated_response(
            data=serializer.data,
            pagination=paginated['pagination'],
        )

    @extend_schema(tags=['Media Content - Salt Mango Tree'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        # Decided before any write, so a failed check leaves nothing half-done.
        can_announce = _can_announce_globally(request)
        serializer = SaltMangoTreeWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        data = serializer.validated_data
        record = MediaContent.objects.create(
            id=str(uuid.uuid4()),
            created_by_id=user_id,
            updated_by_id=user_id,
            **data,
        )

        announced = _notify_new_media_content(
            record, user_id, can_announce_globally=can_announce
        )

        return CustomResponse(
            general_message='Salt Mango Tree episode created successfully.'
            + ('' if announced else ANNOUNCEMENT_SKIPPED_NOTE),
            response=SaltMangoTreeReadSerializer(record).data,
        ).get_success_response()


@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class SaltMangoTreeDetailAPI(PublicGetMixin, APIView):
    """
    GET    /media-content/salt-mango-tree/<record_id>/
    PATCH  /media-content/salt-mango-tree/<record_id>/  (Admin)
    DELETE /media-content/salt-mango-tree/<record_id>/  (Admin)
    """
    authentication_classes = [CustomizePermission]

    def _get_record(self, record_id):
        return MediaContent.objects.filter(
            id=record_id,
            content_type=MediaContent.ContentType.SALT_MANGO_TREE,
            deleted_at__isnull=True,
        ).first()

    @extend_schema(tags=['Media Content - Salt Mango Tree'])
    def get(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Salt Mango Tree episode not found.'
            ).get_failure_response()

        return CustomResponse(
            general_message='Salt Mango Tree episode retrieved.',
            response=SaltMangoTreeReadSerializer(record).data,
        ).get_success_response()

    @extend_schema(tags=['Media Content - Salt Mango Tree'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def patch(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Salt Mango Tree episode not found.'
            ).get_failure_response()

        serializer = SaltMangoTreeWriteSerializer(data=request.data, partial=True)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        user_id = JWTUtils.fetch_user_id(request)
        data = serializer.validated_data
        data.pop('content_type', None)

        for attr, value in data.items():
            setattr(record, attr, value)
        record.updated_by_id = user_id
        record.save()

        return CustomResponse(
            general_message='Salt Mango Tree episode updated.',
            response=SaltMangoTreeReadSerializer(record).data,
        ).get_success_response()

    @extend_schema(tags=['Media Content - Salt Mango Tree'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def delete(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Salt Mango Tree episode not found.'
            ).get_failure_response()

        record.deleted_at = timezone.now()
        record.updated_by_id = JWTUtils.fetch_user_id(request)
        record.save(update_fields=['deleted_at', 'updated_by_id'])

        return CustomResponse(
            general_message='Salt Mango Tree episode deleted.'
        ).get_success_response()


# ─────────────────────────────────────────────────────────────────────────────
# Inspiration Station Radio
# ─────────────────────────────────────────────────────────────────────────────

@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class InspirationStationListCreateAPI(PublicGetMixin, APIView):
    """
    GET  /media-content/inspiration-station/  — Public paginated list.
    POST /media-content/inspiration-station/  — Create an episode (Admin only).
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Media Content - Inspiration Station'])
    def get(self, request):
        qs = _base_qs(MediaContent.ContentType.INSPIRATION_STATION)
        qs = _apply_common_filters(qs, request, has_zone=True)

        paginated = CommonUtils.get_paginated_queryset(
            qs, request,
            search_fields=['title', 'campus', 'description'],
            sort_fields={
                'date': 'date',
                'campus': 'campus',
                'created_at': 'created_at',
            },
        )

        serializer = InspirationStationReadSerializer(paginated['queryset'], many=True)
        return CustomResponse().paginated_response(
            data=serializer.data,
            pagination=paginated['pagination'],
        )

    @extend_schema(tags=['Media Content - Inspiration Station'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        # Decided before any write, so a failed check leaves nothing half-done.
        can_announce = _can_announce_globally(request)
        serializer = InspirationStationWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        data = serializer.validated_data
        record = MediaContent.objects.create(
            id=str(uuid.uuid4()),
            created_by_id=user_id,
            updated_by_id=user_id,
            **data,
        )

        announced = _notify_new_media_content(
            record, user_id, can_announce_globally=can_announce
        )

        return CustomResponse(
            general_message='Inspiration Station episode created successfully.'
            + ('' if announced else ANNOUNCEMENT_SKIPPED_NOTE),
            response=InspirationStationReadSerializer(record).data,
        ).get_success_response()


@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class InspirationStationDetailAPI(PublicGetMixin, APIView):
    """
    GET    /media-content/inspiration-station/<record_id>/
    PATCH  /media-content/inspiration-station/<record_id>/  (Admin)
    DELETE /media-content/inspiration-station/<record_id>/  (Admin)
    """
    authentication_classes = [CustomizePermission]

    def _get_record(self, record_id):
        return MediaContent.objects.filter(
            id=record_id,
            content_type=MediaContent.ContentType.INSPIRATION_STATION,
            deleted_at__isnull=True,
        ).first()

    @extend_schema(tags=['Media Content - Inspiration Station'])
    def get(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Inspiration Station episode not found.'
            ).get_failure_response()

        return CustomResponse(
            general_message='Inspiration Station episode retrieved.',
            response=InspirationStationReadSerializer(record).data,
        ).get_success_response()

    @extend_schema(tags=['Media Content - Inspiration Station'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def patch(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Inspiration Station episode not found.'
            ).get_failure_response()

        serializer = InspirationStationWriteSerializer(data=request.data, partial=True)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        user_id = JWTUtils.fetch_user_id(request)
        data = serializer.validated_data
        data.pop('content_type', None)

        for attr, value in data.items():
            setattr(record, attr, value)
        record.updated_by_id = user_id
        record.save()

        return CustomResponse(
            general_message='Inspiration Station episode updated.',
            response=InspirationStationReadSerializer(record).data,
        ).get_success_response()

    @extend_schema(tags=['Media Content - Inspiration Station'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def delete(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Inspiration Station episode not found.'
            ).get_failure_response()

        record.deleted_at = timezone.now()
        record.updated_by_id = JWTUtils.fetch_user_id(request)
        record.save(update_fields=['deleted_at', 'updated_by_id'])

        return CustomResponse(
            general_message='Inspiration Station episode deleted.'
        ).get_success_response()


# ─────────────────────────────────────────────────────────────────────────────
# Grab Your Superpowers
# ─────────────────────────────────────────────────────────────────────────────

@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class GrabYourSuperpowersListCreateAPI(PublicGetMixin, APIView):
    """
    GET  /media-content/grab-your-superpowers/  — Public paginated list of sessions.
    POST /media-content/grab-your-superpowers/  — Create a session (Admin only).
    """
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Media Content - Grab Your Superpowers'])
    def get(self, request):
        qs = _base_qs(MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS)
        qs = _apply_common_filters(qs, request, has_zone=False)

        paginated = CommonUtils.get_paginated_queryset(
            qs, request,
            search_fields=['title', 'performer', 'campus', 'description'],
            sort_fields={
                'date': 'date',
                'campus': 'campus',
                'created_at': 'created_at',
            },
        )

        serializer = GrabYourSuperpowersReadSerializer(paginated['queryset'], many=True)
        return CustomResponse().paginated_response(
            data=serializer.data,
            pagination=paginated['pagination'],
        )

    @extend_schema(tags=['Media Content - Grab Your Superpowers'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        # Decided before any write, so a failed check leaves nothing half-done.
        can_announce = _can_announce_globally(request)
        serializer = GrabYourSuperpowersWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        data = serializer.validated_data
        record = MediaContent.objects.create(
            id=str(uuid.uuid4()),
            created_by_id=user_id,
            updated_by_id=user_id,
            **data,
        )

        announced = _notify_new_media_content(
            record, user_id, can_announce_globally=can_announce
        )

        return CustomResponse(
            general_message='Grab Your Superpowers session created successfully.'
            + ('' if announced else ANNOUNCEMENT_SKIPPED_NOTE),
            response=GrabYourSuperpowersReadSerializer(record).data,
        ).get_success_response()


@public_endpoint(
    "GET",
    reason="Public media content (PublicGetMixin: GET has no login; writes need one)",
)
class GrabYourSuperpowersDetailAPI(PublicGetMixin, APIView):
    """
    GET    /media-content/grab-your-superpowers/<record_id>/
    PATCH  /media-content/grab-your-superpowers/<record_id>/  (Admin)
    DELETE /media-content/grab-your-superpowers/<record_id>/  (Admin)
    """
    authentication_classes = [CustomizePermission]

    def _get_record(self, record_id):
        return MediaContent.objects.filter(
            id=record_id,
            content_type=MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS,
            deleted_at__isnull=True,
        ).first()

    @extend_schema(tags=['Media Content - Grab Your Superpowers'])
    def get(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Grab Your Superpowers session not found.'
            ).get_failure_response()

        return CustomResponse(
            general_message='Grab Your Superpowers session retrieved.',
            response=GrabYourSuperpowersReadSerializer(record).data,
        ).get_success_response()

    @extend_schema(tags=['Media Content - Grab Your Superpowers'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def patch(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Grab Your Superpowers session not found.'
            ).get_failure_response()

        serializer = GrabYourSuperpowersWriteSerializer(data=request.data, partial=True)
        if not serializer.is_valid():
            return CustomResponse(
                general_message='Invalid data.',
                message=serializer.errors,
            ).get_failure_response()

        user_id = JWTUtils.fetch_user_id(request)
        data = serializer.validated_data
        data.pop('content_type', None)

        for attr, value in data.items():
            setattr(record, attr, value)
        record.updated_by_id = user_id
        record.save()

        return CustomResponse(
            general_message='Grab Your Superpowers session updated.',
            response=GrabYourSuperpowersReadSerializer(record).data,
        ).get_success_response()

    @extend_schema(tags=['Media Content - Grab Your Superpowers'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def delete(self, request, record_id):
        record = self._get_record(record_id)
        if not record:
            return CustomResponse(
                general_message='Grab Your Superpowers session not found.'
            ).get_failure_response()

        record.deleted_at = timezone.now()
        record.updated_by_id = JWTUtils.fetch_user_id(request)
        record.save(update_fields=['deleted_at', 'updated_by_id'])

        return CustomResponse(
            general_message='Grab Your Superpowers session deleted.'
        ).get_success_response()


class MediaContentBulkImportAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Media Content - Import'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def post(self, request):
        file = request.data.get('file')
        if not file:
            return CustomResponse(
                general_message='File is required.',
            ).get_failure_response()

        ALLOWED_CSV_MIME_TYPES = {'text/csv', 'application/csv', 'application/vnd.ms-excel'}
        if file.content_type not in ALLOWED_CSV_MIME_TYPES:
            return CustomResponse(
                general_message='Invalid file type. Please upload a CSV file.',
            ).get_failure_response()

       
        try:
            reader = csv.DictReader(codecs.iterdecode(file, 'utf-8-sig'))
            # Materialize here so decode errors are caught. Read one row past
            # the cap only, so an oversized file is refused without being
            # read in full.
            rows = list(islice(reader, MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS + 1))
        except Exception:
            return CustomResponse(
                general_message='Error reading CSV file. Ensure it is UTF-8 encoded.',
            ).get_failure_response()

        if not rows:
            return CustomResponse(
                general_message='CSV file is empty. No records to import.',
            ).get_failure_response()

        if len(rows) > MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS:
            return CustomResponse(
                general_message=(
                    f'CSV file has more than {MEDIA_CONTENT_BULK_IMPORT_MAX_ROWS} rows. '
                    'Split it into smaller files.'
                ),
            ).get_failure_response()

        user_id = JWTUtils.fetch_user_id(request)
        # Checked once per file and before any write: a file with global rows
        # is announced to everyone only for a Push Notifications holder.
        can_announce = _can_announce_globally(request) if any(
            row.get('content_type', '').strip() in GLOBAL_ANNOUNCEMENT_TYPES
            for row in rows
        ) else False
        success_count = 0
        failed_rows = []

        # Resolve every interest-group name referenced anywhere in the file in
        # one query, instead of one InterestGroup lookup per Office Hours row.
        office_hours_ig_names = {
            name.strip()
            for row in rows
            if row.get('content_type', '').strip() == MediaContent.ContentType.OFFICE_HOURS
            for name in str(row.get('interest_groups') or '').split(',')
            if name.strip()
        }
        ig_by_name = dict(
            InterestGroup.objects.filter(
                name__in=office_hours_ig_names
            ).values_list('name', 'id')
        ) if office_hours_ig_names else {}
        known_ig_ids = set(ig_by_name.values())

        # Rows are validated one at a time (error reporting stays per-row),
        # but the actual writes are batched after the loop: one bulk_create
        # for every MediaContent row, one bulk_create for every IgMediaContentLink,
        # and one bulk_update for the interest_groups field — instead of one
        # INSERT/UPDATE per CSV row.
        pending_records = []
        office_hours_pending = []  # [(record, ig_ids)]

        for row_num, row in enumerate(rows, start=2):
            content_type = row.get('content_type', '').strip()
            row_data = dict(row)

            # Clean up empty values to avoid validation issues
            row_data = {k: v for k, v in row_data.items() if v is not None and str(v).strip() != ''}
            # The write serializers don't declare a `content_type` input field
            # (it's derived from the CSV's own `content_type` column, above,
            # and injected by each serializer's to_internal_value) — and this
            # project's global strict-serializer patch (mulearnbackend/__init__.py)
            # rejects any key not in `self.fields`. Left in, every row fails
            # validation with "Unknown field.".
            row_data.pop('content_type', None)

            if content_type == MediaContent.ContentType.OFFICE_HOURS:
                # Normalize: CSV may use 'topic' instead of 'title'
                if 'topic' in row_data and not row_data.get('title'):
                    row_data['title'] = row_data.pop('topic')
                if 'interest_groups' in row_data:
                    # CSV supplies human-readable IG names; resolve to ids
                    # (the write serializer expects interest_group ids) using
                    # the file-wide map built above.
                    names = [
                        ig.strip()
                        for ig in str(row_data['interest_groups']).split(',')
                        if ig.strip()
                    ]
                    unknown_names = [n for n in names if n not in ig_by_name]
                    if unknown_names:
                        failed_rows.append({
                            "row": row_num,
                            "title": row.get('title') or row.get('topic', ''),
                            "reason": f"Unknown interest group name(s): {', '.join(unknown_names)}.",
                        })
                        continue
                    row_data['interest_groups'] = [ig_by_name[n] for n in names]
                serializer = OfficeHoursWriteSerializer(
                    data=row_data, context={'known_ig_ids': known_ig_ids}
                )

            elif content_type == MediaContent.ContentType.SALT_MANGO_TREE:
                # Normalize: CSV may use 'title' instead of 'topic'
                if 'title' in row_data and not row_data.get('topic'):
                    row_data['topic'] = row_data.pop('title')
                serializer = SaltMangoTreeWriteSerializer(data=row_data)

            elif content_type == MediaContent.ContentType.INSPIRATION_STATION:
                # Normalize: CSV may use 'title' instead of 'topic'
                if 'title' in row_data and not row_data.get('topic'):
                    row_data['topic'] = row_data.pop('title')
                serializer = InspirationStationWriteSerializer(data=row_data)

            elif content_type == MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS:
                serializer = GrabYourSuperpowersWriteSerializer(data=row_data)

            else:
                failed_rows.append({
                    "row": row_num,
                    "title": row.get('title') or row.get('topic', ''),
                    "reason": (
                        f"Invalid or missing content_type: '{content_type}'. "
                        "Must be 'office_hours', 'salt_mango_tree', 'inspiration_station', "
                        "or 'grab_your_superpowers'."
                    ),
                })
                continue

            if serializer.is_valid():
                data = serializer.validated_data
                ig_ids = data.pop('interest_groups', None)
                record = MediaContent(
                    id=str(uuid.uuid4()),
                    created_by_id=user_id,
                    updated_by_id=user_id,
                    **data,
                )
                pending_records.append(record)
                if content_type == MediaContent.ContentType.OFFICE_HOURS:
                    office_hours_pending.append((record, ig_ids or []))
                success_count += 1
            else:
                failed_rows.append({
                    "row": row_num,
                    "title": row.get('title') or row.get('topic', ''),
                    "reason": serializer.errors,
                })

        if pending_records:
            MediaContent.objects.bulk_create(pending_records)

        if office_hours_pending:
            ig_links_to_create = []
            for record, ig_ids in office_hours_pending:
                links = [
                    IgMediaContentLink(
                        id=str(uuid.uuid4()),
                        media_content=record,
                        interest_group_id=ig_id,
                    )
                    for ig_id in ig_ids
                ]
                ig_links_to_create.extend(links)
                record.interest_groups = [link.id for link in links]
            if ig_links_to_create:
                IgMediaContentLink.objects.bulk_create(ig_links_to_create)
            MediaContent.objects.bulk_update(
                [record for record, _ in office_hours_pending], ['interest_groups']
            )

        # One announcement per successfully imported row — individual, not a
        # single digest, same as every other producer in this module.
        announcements_skipped = 0
        for record in pending_records:
            announced = _notify_new_media_content(
                record, user_id, record.interest_groups,
                can_announce_globally=can_announce,
            )
            if not announced and record.content_type in GLOBAL_ANNOUNCEMENT_TYPES:
                announcements_skipped += 1

        return CustomResponse(
            general_message='Bulk import completed.'
            + (ANNOUNCEMENT_SKIPPED_NOTE if announcements_skipped else ''),
            response={
                'success_count': success_count,
                'failed_count': len(failed_rows),
                'failed_rows': failed_rows,
                'announcements_skipped': announcements_skipped,
            }
        ).get_success_response()


class MediaContentBulkExportAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Media Content - Export'])
    @RoleRequired([
        RoleType.ADMIN.value,
        RoleType.ASSOCIATE.value,
        RoleType.IG_LEAD.value,
        RoleType.ZONAL_CAMPUS_LEAD.value,
        RoleType.DISTRICT_CAMPUS_LEAD.value,
    ])
    def get(self, request, content_type):
        if content_type == MediaContent.ContentType.OFFICE_HOURS:
            queryset = list(MediaContent.objects.filter(
                content_type=MediaContent.ContentType.OFFICE_HOURS,
                deleted_at__isnull=True,
            ))
            serializer = OfficeHoursReadSerializer(
                queryset, many=True,
                context={'request': request, 'ig_names_map': _ig_names_map_for_records(queryset)},
            )
        elif content_type == MediaContent.ContentType.SALT_MANGO_TREE:
            queryset = MediaContent.objects.filter(
                content_type=MediaContent.ContentType.SALT_MANGO_TREE,
                deleted_at__isnull=True,
            )
            serializer = SaltMangoTreeReadSerializer(queryset, many=True)
        elif content_type == MediaContent.ContentType.INSPIRATION_STATION:
            queryset = MediaContent.objects.filter(
                content_type=MediaContent.ContentType.INSPIRATION_STATION,
                deleted_at__isnull=True,
            )
            serializer = InspirationStationReadSerializer(queryset, many=True)
        elif content_type == MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS:
            queryset = MediaContent.objects.filter(
                content_type=MediaContent.ContentType.GRAB_YOUR_SUPERPOWERS,
                deleted_at__isnull=True,
            )
            serializer = GrabYourSuperpowersReadSerializer(queryset, many=True)
        else:
            return CustomResponse(
                general_message='Invalid content type. Must be office_hours, salt_mango_tree, '
                                 'inspiration_station, or grab_your_superpowers.'
            ).get_failure_response()

        return CommonUtils.generate_csv(serializer.data, f"{content_type}_export")
        

        
