from django.core.files.storage import FileSystemStorage
from django.db.models import Count, Q
from rest_framework.views import APIView
from django.db import transaction
from db.task import InterestGroup
from db.user import User, Role
from db.campus import CampusExecomRole
from utils.permission import CustomizePermission
from utils.permission import JWTUtils, role_required
from utils.ig_limits import get_max_interest_groups
from utils.response import CustomResponse
from utils.types import RoleType, WebHookActions, WebHookCategory, InterestGroupStatus
from utils.utils import CommonUtils, DiscordWebhooks
from utils import media_keys
from .dash_ig_serializer import (
    InterestGroupSerializer,
    InterestGroupCreateUpdateSerializer,
    InterestGroupRequestSerializer,
    InterestGroupRequestGetSerializer,
    PublicInterestGroupSerializer,
)
import json
from django.core.cache import cache
import uuid
from django.utils.decorators import method_decorator
from api.dashboard.roles.dash_roles_serializer import RoleDashboardSerializer
from db.task import UserIgLink,UserIgLvlLink, Level
from db.user import Role, UserMentor, UserRoleLink
from utils.types import RoleType
from utils.utils import DateTimeUtils
from drf_spectacular.utils import extend_schema
from api.notification.notifications_utils import NotificationUtils


def _validate_muids(request_data, fields=("leads", "mentors", "thinktank")):
    """
    Validate that every muid in the given fields actually exists in the User table.
    Returns (is_valid, error_message).
    """
    for fld in fields:
        raw = request_data.get(fld)
        if not raw:
            continue
        # raw may already be a list (before json.dumps) or a string (already dumped)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                continue
        if not isinstance(raw, list):
            continue

        muids = [
            item.get("muid")
            for item in raw
            if isinstance(item, dict) and item.get("muid")
        ]
        if not muids:
            continue

        existing = set(
            User.objects.filter(muid__in=muids).values_list("muid", flat=True)
        )
        invalid = [m for m in muids if m not in existing]
        if invalid:
            return False, f"Invalid MUIDs in '{fld}': {invalid}"

    return True, None


def _r2_module(image_type):
    return "ig_cover" if image_type == "cover" else "ig_icon"


def _key_field(image_type):
    return "cover_image_key" if image_type == "cover" else "icon_image_key"


def _ig_key_in_use(key, exclude_ig_id=None):
    """True if another Interest Group already points at this key."""
    qs = InterestGroup.objects.filter(Q(cover_image_key=key) | Q(icon_image_key=key))
    if exclude_ig_id:
        qs = qs.exclude(id=exclude_ig_id)
    return qs.exists()


def _validate_ig_image_key(key, image_type, ig_id=None):
    """
    Returns an error message string if `key` must not be attached, else None.

    Checks, cheapest first:
      1. the key is exactly what the media worker issues for this image type
         (right folder, uuid name, .webp) — rejects made-up or cross-module keys;
      2. no other IG already uses it (`ig_id` is the IG being changed, if any),
         so two IGs never share one object;
      3. the object really exists in the public bucket, so a failed or
         invented upload can't leave a dangling URL.
    The file content itself was already validated by the media worker.
    """
    if not media_keys.validate_key(_r2_module(image_type), key):
        return "Invalid image key for this upload type"
    if _ig_key_in_use(key, exclude_ig_id=ig_id):
        return "This image is already used by another Interest Group"
    try:
        if not media_keys.object_exists(key):
            return "Image not found. Please upload it again"
    except media_keys.MediaCheckUnavailable:
        return "Could not verify the image right now. Please try again"
    return None


def _attach_ig_image_key(ig, image_type, key, user_id):
    """
    Points an existing IG's cover_image_key/icon_image_key at a key issued by
    the media worker, recording who changed it.

    The backend has no R2 credentials, so the previously referenced object (if
    any) is not deleted here. It becomes unreferenced, and the media worker's
    scheduled cleanup removes it later (see api/media/views.py).
    """
    field = _key_field(image_type)
    if getattr(ig, field) == key:
        return

    setattr(ig, field, key)
    ig.updated_by_id = user_id
    ig.save(update_fields=[field, "updated_by", "updated_at"])


# " IGLead" — derived rather than hardcoded so it tracks IG_LEAD_ROLE().
_IG_LEAD_ROLE_SUFFIX = RoleType.IG_LEAD_ROLE("")


def _can_view_ig(roles):
    """
    Who may load a single Interest Group.

    Deliberately broader than _can_manage_ig: any IG lead can read any IG,
    so leads can reference how other groups are set up. Mirrors the frontend
    middleware, which admits any role ending in " IGLead".
    """
    return (
        RoleType.ADMIN.value in roles
        or RoleType.IG_LEAD.value in roles
        or any(role.endswith(_IG_LEAD_ROLE_SUFFIX) for role in roles)
    )


def _can_manage_ig(roles, ig):
    """
    Who may edit a single Interest Group.

    Admins and the platform-wide "IG Lead" role cover every IG; the dynamic
    "{code} IGLead" role covers only the IG it belongs to — an AI lead must
    not be able to edit the Web Development group.

    This cannot be expressed with @role_required, because the per-IG role
    title is only known once the IG has been loaded.
    """
    return (
        RoleType.ADMIN.value in roles
        or RoleType.IG_LEAD.value in roles
        or RoleType.IG_LEAD_ROLE(ig.code) in roles
    )


class InterestGroupImageAPI(APIView):
    """
    Attach/replace/remove an Interest Group's cover image or icon image.

    The file itself is uploaded separately, first, to the media worker
    (module="ig_cover"/"ig_icon") — this endpoint only ever receives the
    resulting key, never raw file bytes, and points
    InterestGroup.cover_image_key/icon_image_key at it (see
    utils/media_keys.py and db/task.py). IGs whose image was uploaded before
    this migration existed still fall back to the old MEDIA_ROOT-relative
    path via the cover_image/icon_image properties.

    `image_type` ("cover" or "icon") is bound per-URL via urls.py so the
    same view backs both <pk>/cover-image/ and <pk>/icon-image/.
    """
    authentication_classes = [CustomizePermission]

    def _field_name(self, image_type):
        return "cover_image" if image_type == "cover" else "icon_image"

    @extend_schema(
        tags=['Dashboard - Ig'],
        description=(
            "Attach or replace an Interest Group's cover/icon image. Expects "
            "a 'key' field returned by the media worker upload, not a raw file."
        ),
    )
    def post(self, request, pk, image_type):
        roles = JWTUtils.fetch_role(request)

        ig = InterestGroup.objects.filter(id=pk).first()
        if not ig:
            return CustomResponse(general_message="Interest Group Does Not Exist").get_failure_response()

        if not _can_manage_ig(roles, ig):
            return CustomResponse(
                general_message="You do not have permission to manage this Interest Group"
            ).get_failure_response()

        key = request.data.get("key")
        if not key:
            return CustomResponse(general_message="No key provided").get_failure_response()

        error = _validate_ig_image_key(key, image_type, ig_id=ig.id)
        if error:
            return CustomResponse(general_message=error).get_failure_response()

        _attach_ig_image_key(ig, image_type, key, JWTUtils.fetch_user_id(request))

        return CustomResponse(
            response={self._field_name(image_type): getattr(ig, self._field_name(image_type))}
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Remove an Interest Group's cover/icon image.",
    )
    def delete(self, request, pk, image_type):
        roles = JWTUtils.fetch_role(request)

        ig = InterestGroup.objects.filter(id=pk).first()
        if not ig:
            return CustomResponse(general_message="Interest Group Does Not Exist").get_failure_response()

        if not _can_manage_ig(roles, ig):
            return CustomResponse(
                general_message="You do not have permission to manage this Interest Group"
            ).get_failure_response()

        # An IG can have an R2 key, a pre-migration file on local disk, or both.
        # The cover_image/icon_image properties fall back to the disk file when
        # the key is empty, so both must go or the old image would reappear.
        field = _key_field(image_type)
        fs = FileSystemStorage()
        legacy_path = ig.legacy_image_path(image_type)
        has_key = bool(getattr(ig, field))
        has_legacy_file = fs.exists(legacy_path)
        if not has_key and not has_legacy_file:
            return CustomResponse(general_message="No image found").get_failure_response()

        if has_key:
            setattr(ig, field, None)
            ig.updated_by_id = JWTUtils.fetch_user_id(request)
            ig.save(update_fields=[field, "updated_by", "updated_at"])
        if has_legacy_file:
            fs.delete(legacy_path)

        return CustomResponse(general_message="Image removed successfully").get_success_response()


class InterestGroupAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Retrieve Interest Group.",
        responses={200: InterestGroupSerializer},
    )
    def get(self, request):
        # Prefetching user_ig_link_ig loaded every member of every IG on the
        # page; the serializer only reads the active mentors.
        ig_queryset = (
            InterestGroup.objects.select_related("created_by", "updated_by", "sponsor_company")
            .prefetch_related(*ig_serializer_prefetches())
            .annotate(members=_ig_member_count())
            .all()
        )
        paginated_queryset = CommonUtils.get_paginated_queryset(
            ig_queryset,
            request,
            [
                "name",
                "created_by__full_name",
                "updated_by__full_name",
            ],
            {
                "name": "name",
                "members": "members",
                "status": "status",
                "updated_on": "updated_at",
                "updated_by": "updated_by__full_name",
                "created_on": "created_at",
                "created_by": "created_by__full_name",
            },
        )

        page = list(paginated_queryset.get("queryset"))
        ig_serializer_data = InterestGroupSerializer(
            page, many=True, context=get_ig_list_context(page)
        ).data

        return CustomResponse().paginated_response(
            data=ig_serializer_data, pagination=paginated_queryset.get("pagination")
        )

    @role_required([RoleType.ADMIN.value, RoleType.IG_LEAD.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description=(
            "Create Interest Group. Accepts optional 'cover_image'/'icon_image' "
            "string fields — image keys returned by the media worker upload, "
            "not raw files."
        ),
        request=InterestGroupCreateUpdateSerializer,
        responses={200: RoleDashboardSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        request_data = request.data.copy()

        # Validate MUIDs for leads/mentors before serializing
        is_valid, error_msg = _validate_muids(request_data)
        if not is_valid:
            return CustomResponse(general_message=error_msg).get_failure_response()

        # Validate any inline image keys up front, before creating anything —
        # a bad key must not leave a half-created IG behind. The files
        # themselves were already validated and stored by the media worker.
        cover_key = request_data.get("cover_image")
        icon_key = request_data.get("icon_image")
        # The serializer doesn't declare these, and the global strict-serializer
        # patch (mulearnbackend/__init__.py) rejects unknown keys.
        request_data.pop("cover_image", None)
        request_data.pop("icon_image", None)
        for image_type, key in (("cover", cover_key), ("icon", icon_key)):
            if key:
                error = _validate_ig_image_key(key, image_type)
                if error:
                    return CustomResponse(general_message=error).get_failure_response()

        # serialize JSON-able fields to strings for DB storage
        for fld in [
            "prerequisites",
            "career_opportunities",
            "top_blogs",
            "people_to_follow",
            "leads",
            "mentors",
            "thinktank",
        ]:
            if fld in request_data and not isinstance(request_data.get(fld), str):
                try:
                    request_data[fld] = json.dumps(request_data.get(fld))
                except Exception:
                    pass

        request_data["created_by"] = request_data["updated_by"] = user_id

        serializer = InterestGroupCreateUpdateSerializer(
            data=request_data,
        )

        if serializer.is_valid():
            with transaction.atomic():
                # Image keys go into the same INSERT as the IG itself.
                ig_instance = serializer.save(
                    cover_image_key=cover_key or None,
                    icon_image_key=icon_key or None,
                )

                ig_name = request_data.get("name")
                ig_code = request_data.get("code")

                roles_to_ensure = [
                    {
                        "title": ig_name,
                        "description": f"{ig_name} Interest Group Member",
                        "is_execom_role": False,
                    },
                    {
                        "title": RoleType.IG_CAMPUS_LEAD_ROLE(ig_code),
                        "description": f"{ig_name} Interest Group Campus Lead",
                        "is_execom_role": True,
                    },
                    {
                        "title": RoleType.IG_LEAD_ROLE(ig_code),
                        "description": f"{ig_name} Interest Group Lead",
                        "is_execom_role": False,
                    },
                ]

                for role_data in roles_to_ensure:
                    Role.objects.get_or_create(
                        title=role_data["title"],
                        defaults={
                            "id": str(uuid.uuid4()),
                            "description": role_data["description"],
                            "created_by_id": request_data.get("created_by"),
                            "updated_by_id": request_data.get("updated_by"),
                            "is_execom_role": role_data["is_execom_role"],
                        }
                    )

            DiscordWebhooks.general_updates(
                WebHookCategory.INTEREST_GROUP.value,
                WebHookActions.CREATE.value,
                request_data.get("name"),
                request_data.get("code"),
            )

            response_data = dict(serializer.data)
            if cover_key:
                response_data["cover_image"] = ig_instance.cover_image
            if icon_key:
                response_data["icon_image"] = ig_instance.icon_image

            return CustomResponse(
                response={"interestGroup": response_data}
            ).get_success_response()

        return CustomResponse(general_message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value,RoleType.IG_LEAD.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Update Interest Group.",
        request=InterestGroupCreateUpdateSerializer,
        responses={200: InterestGroupSerializer},
    )
    def put(self, request, pk):
        user_id = JWTUtils.fetch_user_id(request)
        ig = InterestGroup.objects.get(id=pk)

        ig_old_name = ig.name
        ig_old_code = ig.code

        request_data = request.data

        # Validate MUIDs for leads/mentors before serializing
        is_valid, error_msg = _validate_muids(request_data)
        if not is_valid:
            return CustomResponse(general_message=error_msg).get_failure_response()

        for fld in [
            "prerequisites",
            "career_opportunities",
            "top_blogs",
            "people_to_follow",
            "leads",
            "mentors",
            "thinktank",
        ]:
            if fld in request_data and not isinstance(request_data.get(fld), str):
                try:
                    request_data[fld] = json.dumps(request_data.get(fld))
                except Exception:
                    pass
        request_data["updated_by"] = user_id

        serializer = InterestGroupCreateUpdateSerializer(
            data=request_data, instance=ig, partial=True
        )

        if serializer.is_valid():
            serializer.save()
            ig_new_name = ig.name
            ig_new_code = ig.code

            ig_role = Role.objects.filter(title=ig_old_name).first()

            if ig_role:
                ig_role.title = ig_new_name
                ig_role.description = ig_new_name + " Interest Group Member"
                ig_role.save()

            ig_campus_lead_role = Role.objects.filter(
                title=RoleType.IG_CAMPUS_LEAD_ROLE(ig_old_code)
            ).first()

            if ig_campus_lead_role:
                ig_campus_lead_role.title = RoleType.IG_CAMPUS_LEAD_ROLE(ig_new_code)
                ig_campus_lead_role.description = (
                    ig_new_name + " Interest Group Campus Lead"
                )
                ig_campus_lead_role.save()

            # Co-Lead is a peer role to Campus Lead above and must be renamed the same way —
            # otherwise its holder is silently orphaned under the old code (see PR history).
            ig_campus_colead_role = Role.objects.filter(
                title=RoleType.IG_CAMPUS_COLEAD_ROLE(ig_old_code)
            ).first()

            if ig_campus_colead_role:
                ig_campus_colead_role.title = RoleType.IG_CAMPUS_COLEAD_ROLE(ig_new_code)
                ig_campus_colead_role.description = (
                    ig_new_name + " Interest Group Campus Co-Lead"
                )
                ig_campus_colead_role.save()

            # The campus_execom_role catalog is a separate, decoupled directory (no FK to
            # `Role`) that also stores these code-derived titles for the campus dashboard's
            # role picker. Keep it in sync too, or the old-code titles linger there forever
            # and leak into every campus's assignable-role list as if they were generic roles.
            for old_title, new_title in (
                (RoleType.IG_CAMPUS_LEAD_ROLE(ig_old_code), RoleType.IG_CAMPUS_LEAD_ROLE(ig_new_code)),
                (RoleType.IG_CAMPUS_COLEAD_ROLE(ig_old_code), RoleType.IG_CAMPUS_COLEAD_ROLE(ig_new_code)),
            ):
                if old_title == new_title:
                    continue
                catalog_row = CampusExecomRole.objects.filter(title__iexact=old_title).first()
                if catalog_row is None:
                    continue
                if CampusExecomRole.objects.filter(title__iexact=new_title).exclude(pk=catalog_row.pk).exists():
                    # A row for the new-code title already exists (shouldn't normally
                    # happen) — drop the stale old-code row instead of violating the
                    # catalog's unique constraint on title.
                    catalog_row.delete()
                    continue
                catalog_row.title = new_title
                catalog_row.updated_by_id = user_id
                catalog_row.save()

            ig_lead_role = Role.objects.filter(
                title=RoleType.IG_LEAD_ROLE(ig_old_code)
            ).first()

            if ig_lead_role:
                ig_lead_role.title = RoleType.IG_LEAD_ROLE(ig_new_code)
                ig_lead_role.description = ig_new_name + " Interest Group Lead"
                ig_lead_role.save()

            DiscordWebhooks.general_updates(
                WebHookCategory.INTEREST_GROUP.value,
                WebHookActions.EDIT.value,
                ig_new_name,
                ig_new_code,
                ig_old_name,
                ig_old_code,
            )
            return CustomResponse(
                response={"interestGroup": serializer.data}
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value, RoleType.IG_LEAD.value])
    @extend_schema(tags=['Dashboard - Ig'], description="Delete Interest Group.",
        responses={200: InterestGroupSerializer},
    )
    def delete(self, request, pk):
        ig = InterestGroup.objects.filter(id=pk).first()

        if ig is None:
            return CustomResponse(general_message="invalid ig").get_success_response()
        ig_role = Role.objects.filter(title=ig.name).first()
        if ig_role:
            ig_role.delete()
        ig_campus_role = Role.objects.filter(
            title=RoleType.IG_CAMPUS_LEAD_ROLE(ig.code)
        ).first()
        if ig_campus_role:
            ig_campus_role.delete()
        ig_lead_role = Role.objects.filter(title=RoleType.IG_LEAD_ROLE(ig.code)).first()
        if ig_lead_role:
            ig_lead_role.delete()
        ig.delete()

        DiscordWebhooks.general_updates(
            WebHookCategory.INTEREST_GROUP.value,
            WebHookActions.DELETE.value,
            ig.name,
            ig.code,
        )
        return CustomResponse(
            general_message="ig deleted successfully"
        ).get_success_response()


class InterestGroupActivateAPIView(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.IG_LEAD.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Activate an Interest Group.",
        responses={200: InterestGroupSerializer},
    )
    def post(self, request, pk):
        ig = InterestGroup.objects.filter(id=pk).first()
        if not ig:
            return CustomResponse(general_message="Interest Group not found").get_failure_response()

        if ig.status == InterestGroupStatus.ACTIVE.value:
            return CustomResponse(general_message="Interest Group is already active").get_failure_response()

        ig.status = InterestGroupStatus.ACTIVE.value
        ig.updated_by_id = JWTUtils.fetch_user_id(request)
        ig.save()

        return CustomResponse(general_message=f"{ig.name} activated").get_success_response()


class InterestGroupDeactivateAPIView(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.IG_LEAD.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Deactivate an Interest Group.",
        responses={200: InterestGroupSerializer},
    )
    def post(self, request, pk):
        ig = InterestGroup.objects.filter(id=pk).first()
        if not ig:
            return CustomResponse(general_message="Interest Group not found").get_failure_response()

        if ig.status == InterestGroupStatus.INACTIVE.value:
            return CustomResponse(general_message="Interest Group is already inactive").get_failure_response()

        ig.status = InterestGroupStatus.INACTIVE.value
        ig.updated_by_id = JWTUtils.fetch_user_id(request)
        ig.save()

        return CustomResponse(general_message=f"{ig.name} deactivated").get_success_response()


class InterestGroupCSV(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Retrieve Interest Group C S V.",
        responses={200: InterestGroupSerializer},
    )
    def get(self, request):
        ig_serializer = list(
            InterestGroup.objects.select_related("created_by", "updated_by", "sponsor_company")
            .prefetch_related(*ig_serializer_prefetches())
            .annotate(members=_ig_member_count())
        )

        ig_serializer_data = InterestGroupSerializer(
            ig_serializer, many=True, context=get_ig_list_context(ig_serializer)
        ).data

        return CommonUtils.generate_csv(ig_serializer_data, "Interest Group")


class InterestGroupGetAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Retrieve Interest Group Get.",
        responses={200: InterestGroupSerializer},
    )
    def get(self, request, pk):
        """Allow Admin or any IG lead to load the IG."""
        roles = JWTUtils.fetch_role(request)
        ig_data = (
            InterestGroup.objects.filter(id=pk)
            .select_related("created_by", "updated_by", "sponsor_company")
            .prefetch_related(*ig_serializer_prefetches())
            .annotate(members=_ig_member_count())
            .first()
        )

        if not ig_data:
            return CustomResponse(
                general_message="Interest Group Does Not Exist"
            ).get_failure_response()

        if not _can_view_ig(roles):
            return CustomResponse(
                general_message="You do not have permission to view this Interest Group"
            ).get_failure_response()

        serializer = InterestGroupSerializer(
            ig_data, many=False, context=get_ig_list_context([ig_data])
        )

        return CustomResponse(
            response={"interestGroup": serializer.data}
        ).get_success_response()

    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Partially update Interest Group Get.",
        request=InterestGroupCreateUpdateSerializer,
        responses={200: InterestGroupSerializer},
    )
    def patch(self, request, pk):
        """Allow IG Lead or Admin to update IG editable fields."""
        user_id = JWTUtils.fetch_user_id(request)
        roles = JWTUtils.fetch_role(request)
        ig = InterestGroup.objects.filter(id=pk).first()
        if not ig:
            return CustomResponse(general_message="Interest Group Does Not Exist").get_failure_response()

        if not _can_manage_ig(roles, ig):
            return CustomResponse(general_message="You do not have permission to update this Interest Group").get_failure_response()

        request_data = request.data

        # Validate MUIDs for leads/mentors before serializing
        is_valid, error_msg = _validate_muids(request_data)
        if not is_valid:
            return CustomResponse(general_message=error_msg).get_failure_response()

        for fld in [
            "prerequisites",
            "career_opportunities",
            "top_blogs",
            "people_to_follow",
            "leads",
            "mentors",
            "thinktank",
        ]:
            if fld in request_data and not isinstance(request_data.get(fld), str):
                try:
                    request_data[fld] = json.dumps(request_data.get(fld))
                except Exception:
                    pass
        request_data["updated_by"] = user_id

        serializer = InterestGroupCreateUpdateSerializer(data=request_data, instance=ig, partial=True)

        if serializer.is_valid():
            serializer.save()

            # ── Side-effect: sync the per-IG lead role with the leads list ──────
            # Without this the Leads field is cosmetic: the muids are stored on
            # the IG row, but the user never receives "{code} IGLead" and so
            # cannot edit the IG they were just made lead of.
            #
            # When "leads" is present it is treated as the COMPLETE set of leads
            # for this IG — anyone dropped from it loses the role. A payload
            # without the key leaves lead roles untouched, so unrelated partial
            # updates are safe. The frontend only sends "leads" when it changed.
            if "leads" in request.data:
                raw_leads = request.data.get("leads")
                if isinstance(raw_leads, str):
                    try:
                        raw_leads = json.loads(raw_leads)
                    except Exception:
                        raw_leads = []
                if not isinstance(raw_leads, list):
                    raw_leads = []

                lead_role, _ = Role.objects.get_or_create(
                    title=RoleType.IG_LEAD_ROLE(ig.code),
                    defaults={
                        "id": str(uuid.uuid4()),
                        "description": f"{ig.name} Interest Group Lead",
                        "created_by_id": user_id,
                        "updated_by_id": user_id,
                    },
                )

                desired_lead_muids = {
                    (item.get("muid") if isinstance(item, dict) else item)
                    for item in raw_leads
                }
                desired_lead_muids.discard(None)
                desired_lead_muids.discard("")

                # Revoke first, so a lead moved out of the list loses access even
                # if their replacement's muid turns out to be invalid. Deleted
                # rather than deactivated to match the role-transfer logic in
                # dash_campus_helper.assign_ig_campus_lead().
                UserRoleLink.objects.filter(role=lead_role).exclude(
                    user__muid__in=desired_lead_muids
                ).delete()

                for muid in desired_lead_muids:
                    target_user = User.objects.filter(muid=muid).first()
                    if not target_user:
                        continue

                    _, lead_link_created = UserRoleLink.objects.get_or_create(
                        user=target_user,
                        role=lead_role,
                        defaults={"verified": True, "created_by_id": user_id},
                    )

                    if lead_link_created:
                        caller = User.objects.filter(id=user_id).first()
                        caller_name = caller.full_name if caller else "An admin"
                        NotificationUtils.insert_notification(
                            user=target_user,
                            title=f"IG Lead: {ig.name}"[:50],
                            description=(
                                f"{caller_name} has assigned you as a Lead for "
                                f"{ig.name}. You can now edit this interest group."
                            )[:200],
                            button='View',
                            url=f'/interest-groups/{ig.id}/',
                            created_by=caller,
                        )

            # ── Side-effect: assign Mentor role + UserIgLink for new mentors ────
            raw_mentors = request.data.get("mentors")
            if raw_mentors:
                if isinstance(raw_mentors, str):
                    try:
                        raw_mentors = json.loads(raw_mentors)
                    except Exception:
                        raw_mentors = []

                mentor_role = Role.objects.filter(title=RoleType.MENTOR.value).first()
                for item in (raw_mentors or []):
                    muid = item.get("muid") if isinstance(item, dict) else item
                    if not muid:
                        continue
                    target_user = User.objects.filter(muid=muid).first()
                    if not target_user:
                        continue

                    # 1. Ensure the mentor's single profile row exists. Tier
                    # membership is never stored here — it's additive via the
                    # MentorScopeGrant below, so a Company/Campus mentor
                    # gaining IG-mentor authority never touches any other
                    # tier's grant.
                    now = DateTimeUtils.get_current_utc_time()
                    mentor_profile, created = UserMentor.objects.get_or_create(
                        user=target_user,
                        defaults={
                            "created_by_id": user_id,
                            "updated_by_id": user_id,
                            "created_at":    now,
                            "updated_at":    now,
                        },
                    )

                    # 1b. Grant IG-scoped authority additively.
                    from db.user import MentorScopeGrant
                    grant, grant_created = MentorScopeGrant.objects.get_or_create(
                        mentor=mentor_profile,
                        scope_type=MentorScopeGrant.ScopeType.IG_MENTOR,
                        scope_id=str(ig.id),
                        defaults={
                            "is_active":     True,
                            "granted_by_id": user_id,
                            "granted_at":    now,
                        },
                    )
                    if not grant_created and not grant.is_active:
                        grant.is_active = True
                        grant.revoked_by = None
                        grant.revoked_at = None
                        grant.save(update_fields=["is_active", "revoked_by", "revoked_at"])

                    # 2. Assign Mentor role (idempotent)
                    if mentor_role:
                        UserRoleLink.objects.get_or_create(
                            user=target_user,
                            role=mentor_role,
                            defaults={"verified": True, "created_by_id": user_id},
                        )

                    # 3. Create active UserIgLink (idempotent)
                    link, link_created = UserIgLink.objects.get_or_create(
                        user=target_user,
                        ig=ig,
                        assignment_type=UserIgLink.AssignmentType.MENTOR,
                        defaults={
                            "is_active":      True,
                            "assigned_by_id": user_id,
                            "created_by_id":  user_id,
                        },
                    )
                    if not link_created and not link.is_active:
                        link.is_active = True
                        link.assigned_by_id = user_id
                        link.save()

                    # 4. Notify the newly assigned mentor
                    if created or grant_created or link_created:
                        caller = User.objects.filter(id=user_id).first()
                        caller_name = caller.full_name if caller else "An IG Lead"
                        NotificationUtils.insert_notification(
                            user=target_user,
                            title=f"IG Mentor: {ig.name}"[:50],
                            description=(
                                f"{caller_name} has assigned you as an IG Mentor for "
                                f"{ig.name}. You can now create sessions and manage "
                                f"tasks within this interest group."
                            )[:200],
                            button='View',
                            url=f'/interest-groups/{ig.id}/',
                            created_by=caller,
                        )

            return CustomResponse(response={"interestGroup": serializer.data}).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()


class InterestGroupRequestAPI(APIView):
    """API endpoint for users to submit and retrieve IG creation requests."""
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.COMPANY.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Retrieve Interest Group Request.",
        responses={200: InterestGroupRequestGetSerializer},
    )
    def get(self, request):
        """Retrieve Interest Group requests created by a company user.
        
        Query Parameters:
            - user_id (optional): Filter by specific company user ID. 
              If not provided, defaults to the authenticated user's ID.
              Only admins can query other users' requests.
            - status (optional): Filter by IG status (requested, active, rejected, cancelled)
        """
        user_id = JWTUtils.fetch_user_id(request)
        roles = JWTUtils.fetch_role(request)
        target_user_id = request.query_params.get('user_id')
        status_filter = request.query_params.get('status')
        is_admin = RoleType.ADMIN.value in roles

        ig_queryset = InterestGroup.objects.select_related(
            "created_by", "updated_by", "sponsor_company"
        ).prefetch_related(
            *ig_serializer_prefetches(),
            "created_by__user_role_link_user__role",
            "created_by__user_organization_link_user__org"
        ).annotate(members=_ig_member_count())
        
        if target_user_id:
            if target_user_id != user_id and not is_admin:
                return CustomResponse(
                    general_message="You can only view your own IG requests"
                ).get_failure_response()
            ig_queryset = ig_queryset.filter(created_by_id=target_user_id)
        else:
            if not is_admin:
                ig_queryset = ig_queryset.filter(created_by_id=user_id)

        if status_filter:
            valid_statuses = ['active', 'requested', 'cancelled', 'rejected']
            if status_filter not in valid_statuses:
                return CustomResponse(
                    general_message=f"Invalid status. Must be one of: {', '.join(valid_statuses)}"
                ).get_failure_response()
            ig_queryset = ig_queryset.filter(status=status_filter)
        else:
            # Default ("All") view excludes cancelled requests; use ?status=cancelled to see them.
            ig_queryset = ig_queryset.exclude(status='cancelled')

        paginated_queryset = CommonUtils.get_paginated_queryset(
            ig_queryset,
            request,
            ["name", "code", "category"],
            {
                "name": "name",
                "status": "status",
                "ig_name": "name",
                "user_full_name": "created_by__full_name",
                "created_at": "created_at",
                "created_on": "created_at",
                "updated_on": "updated_at",
            },
        )

        page = list(paginated_queryset.get("queryset"))
        ig_serializer_data = InterestGroupRequestGetSerializer(
            page, many=True, context=get_ig_list_context(page)
        ).data
        
        return CustomResponse().paginated_response(
            data=ig_serializer_data, 
            pagination=paginated_queryset.get("pagination")
        )

    @role_required([RoleType.ADMIN.value, RoleType.COMPANY.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description=(
            "Create Interest Group Request. Accepts optional "
            "'cover_image'/'icon_image' string fields — image keys returned by "
            "the media worker upload, not raw files."
        ),
        request=InterestGroupRequestSerializer,
        responses={200: InterestGroupSerializer},
    )
    def post(self, request):
        """Submit a new Interest Group creation request."""
        user_id = JWTUtils.fetch_user_id(request)

        request_data = request.data.copy()

        # Validate MUIDs for leads/mentors before serializing
        is_valid, error_msg = _validate_muids(request_data)
        if not is_valid:
            return CustomResponse(general_message=error_msg).get_failure_response()

        # Validate any inline image keys up front, before creating anything —
        # a bad key must not leave a half-created request behind. The files
        # themselves were already validated and stored by the media worker.
        cover_key = request_data.get("cover_image")
        icon_key = request_data.get("icon_image")
        # Not declared on the serializer; the strict patch would reject them.
        request_data.pop("cover_image", None)
        request_data.pop("icon_image", None)
        for image_type, key in (("cover", cover_key), ("icon", icon_key)):
            if key:
                error = _validate_ig_image_key(key, image_type)
                if error:
                    return CustomResponse(general_message=error).get_failure_response()

        for fld in [
            "prerequisites",
            "career_opportunities",
            "top_blogs",
            "people_to_follow",
            "leads",
            "mentors",
            "thinktank",
        ]:
            if fld in request_data and not isinstance(request_data.get(fld), str):
                try:
                    request_data[fld] = json.dumps(request_data.get(fld))
                except Exception:
                    pass

        serializer = InterestGroupRequestSerializer(data=request_data)

        if serializer.is_valid():
            # One INSERT, image keys included — no follow-up UPDATE to keep atomic.
            ig_instance = serializer.save(
                created_by_id=user_id,
                updated_by_id=user_id,
                status="requested",
                cover_image_key=cover_key or None,
                icon_image_key=icon_key or None,
            )

            response_serializer = InterestGroupSerializer(ig_instance)
            
            return CustomResponse(
                response={"interestGroup": response_serializer.data},
                general_message="Interest Group request submitted successfully. It will be reviewed by admins."
            ).get_success_response()

        return CustomResponse(
            general_message=serializer.errors
        ).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Partially update Interest Group Request.",
        responses={200: InterestGroupSerializer},
    )
    def patch(self, request, pk):
        """Update Interest Group request status (Admin only).
        
        Allowed status transitions:
            - requested → active
            - requested → rejected
            - requested → cancelled
            - any status → any status (admin override)
        """
        user_id = JWTUtils.fetch_user_id(request)
        
        try:
            ig = InterestGroup.objects.get(id=pk)
        except InterestGroup.DoesNotExist:
            return CustomResponse(
                general_message="Interest Group not found"
            ).get_failure_response()

        new_status = request.data.get('status')

        valid_statuses = ['active', 'requested', 'cancelled', 'rejected']
        if not new_status:
            return CustomResponse(
                general_message="Status field is required"
            ).get_failure_response()
        
        if new_status not in valid_statuses:
            return CustomResponse(
                general_message=f"Invalid status. Must be one of: {', '.join(valid_statuses)}"
            ).get_failure_response()

        ig.status = new_status
        ig.updated_by_id = user_id
        ig.save()

        # Notify the original requester
        actor = User.objects.filter(id=user_id).first()
        requester = ig.created_by
        if actor and requester and str(requester.id) != user_id:
            if new_status == 'active':
                NotificationUtils.insert_notification(
                    user=requester,
                    title='Interest Group Approved',
                    description=f'Your Interest Group request "{ig.name}" has been approved and is now active!',
                    button='View',
                    url=f'/interest-groups/{ig.id}/',
                    created_by=actor,
                )
            elif new_status == 'rejected':
                NotificationUtils.insert_notification(
                    user=requester,
                    title='Interest Group Rejected',
                    description=f'Your Interest Group request "{ig.name}" has been rejected.',
                    button=None,
                    url=None,
                    created_by=actor,
                )

        response_serializer = InterestGroupSerializer(ig)
        
        return CustomResponse(
            response={"interestGroup": response_serializer.data},
            general_message=f"Interest Group status updated to '{new_status}'"
        ).get_success_response()

    @role_required([RoleType.ADMIN.value, RoleType.COMPANY.value])
    @extend_schema(
        tags=['Dashboard - Ig'],
        description=(
            "Cancel an IG creation request. "
            "Company users can only cancel their own requests that are still in 'requested' status. "
            "Admins can cancel any request regardless of status or owner."
        ),
        responses={200: InterestGroupSerializer},
    )
    def delete(self, request, pk):
        """Cancel an IG creation request.

        - Company users: can cancel only their own request, only when status='requested'.
        - Admins: can cancel any request at any status.
        """
        user_id = JWTUtils.fetch_user_id(request)
        roles = JWTUtils.fetch_role(request)
        is_admin = RoleType.ADMIN.value in roles

        try:
            ig = InterestGroup.objects.get(id=pk)
        except InterestGroup.DoesNotExist:
            return CustomResponse(
                general_message="Interest Group request not found."
            ).get_failure_response()

        # Ownership check for non-admins
        if not is_admin and str(ig.created_by_id) != str(user_id):
            return CustomResponse(
                general_message="You can only cancel your own IG requests."
            ).get_failure_response()

        # Status check for non-admins — only 'requested' can be cancelled by the requester
        if not is_admin and ig.status != 'requested':
            return CustomResponse(
                general_message=f"Cannot cancel a request that is already '{ig.status}'. Only 'requested' status can be cancelled."
            ).get_failure_response()

        ig.status = 'cancelled'
        ig.updated_by_id = user_id
        ig.save()

        return CustomResponse(
            general_message="Interest Group request cancelled successfully."
        ).get_success_response()


def get_ig_list_context(ig_queryset):
    import json
    from db.user import User, Socials, UserMentor
    from db.task import UserIgLink

    # 1. Collect all MUIDs from leads and thinktank columns across all IGs
    all_muids = set()
    for ig in ig_queryset:
        for field in ["leads", "thinktank"]:
            val = getattr(ig, field, None)
            if isinstance(val, str) and val:
                try:
                    parsed = json.loads(val)
                    if isinstance(parsed, list):
                        for item in parsed:
                            if isinstance(item, dict):
                                muid = item.get("muid")
                                if muid:
                                    all_muids.add(muid)
                except Exception:
                    pass

    # 2. Batch-fetch users by these MUIDs
    user_map = {}
    if all_muids:
        users = User.objects.filter(muid__in=all_muids)
        user_map = {u.muid: u for u in users}

    # 3. Collect all user IDs (leads + thinktank users + prefetched mentors)
    all_user_ids = set()
    for u in user_map.values():
        all_user_ids.add(u.id)

    # For mentors, we retrieve them from the prefetched user_ig_link_ig
    for ig in ig_queryset:
        if hasattr(ig, "_prefetched_objects_cache") and "user_ig_link_ig" in ig._prefetched_objects_cache:
            links = [
                link for link in ig.user_ig_link_ig.all()
                if link.assignment_type == UserIgLink.AssignmentType.MENTOR and link.is_active
            ]
        else:
            links = UserIgLink.objects.filter(
                ig=ig,
                assignment_type=UserIgLink.AssignmentType.MENTOR,
                is_active=True,
            ).select_related("user")
        
        for link in links:
            all_user_ids.add(link.user_id)

    # 4. Batch-fetch socials and mentor profiles for all these users
    socials_map = {}
    mentor_profiles_map = {}
    if all_user_ids:
        socials_qs = Socials.objects.filter(user_id__in=all_user_ids).values(
            "user_id", "github", "facebook", "instagram", "linkedin",
            "dribble", "behance", "stackoverflow", "medium", "hackerrank"
        )
        socials_map = {s["user_id"]: s for s in socials_qs}
        # mentor_profiles_map stays empty: no serializer field reads it.

    # 5. Approved mentor applications of every mentor on the page (this was
    #    one query per IG inside _resolve_ig_mentors).
    from db.user import MentorApplication
    mentor_user_ids = set()
    for ig in ig_queryset:
        if hasattr(ig, "_prefetched_objects_cache") and "user_ig_link_ig" in ig._prefetched_objects_cache:
            mentor_user_ids.update(
                link.user_id for link in ig.user_ig_link_ig.all()
                if link.assignment_type == UserIgLink.AssignmentType.MENTOR and link.is_active
            )
    mentor_applications_map = {
        a.user_id: a
        for a in MentorApplication.objects.filter(
            user_id__in=mentor_user_ids,
            status=MentorApplication.Status.APPROVED,
        ).select_related("org")
    } if mentor_user_ids else {}

    # Company of each mentor whose application has no org: the user's
    # lowest-id Company link, as get_mentor_company looks it up (it ran two
    # queries per such mentor).
    from db.organization import UserOrganizationLink
    from utils.types import OrganizationType
    no_org_ids = [uid for uid, a in mentor_applications_map.items() if a.org_id is None]
    mentor_company_map = {uid: None for uid in no_org_ids}
    if no_org_ids:
        for uid, title in (
            UserOrganizationLink.objects.filter(
                user_id__in=no_org_ids, org__org_type=OrganizationType.COMPANY.value
            ).order_by("pk").values_list("user_id", "org__title")
        ):
            if mentor_company_map[uid] is None:
                mentor_company_map[uid] = title

    return {
        "user_map": user_map,
        "socials_map": socials_map,
        "mentor_profiles_map": mentor_profiles_map,
        "mentor_socials_map": socials_map,
        "mentor_applications_map": mentor_applications_map,
        "mentor_company_map": mentor_company_map,
    }


# Both IG list endpoints take no parameters and return the same payload to every
# caller. They used cache_page, whose key includes the full query string, so
# ?x=<anything> stored a new copy of the whole list in Redis (unbounded keys).
# They now use one fixed key each with the same 10-minute TTL.
IG_LIST_CACHE_TTL = 60 * 10


def _mentor_links_prefetch():
    """
    Only active mentor links: that is all the list serializers and
    get_ig_list_context read from user_ig_link_ig. Prefetching every link
    (every learner of every IG, with its User) loaded the whole membership
    table into memory on each rebuild.
    """
    from django.db.models import Prefetch
    from db.task import UserIgLink

    return Prefetch(
        "user_ig_link_ig",
        queryset=UserIgLink.objects.filter(
            assignment_type=UserIgLink.AssignmentType.MENTOR, is_active=True
        ).select_related("user"),
    )


def ig_serializer_prefetches():
    """
    Everything InterestGroupSerializer reads per IG, loaded once for the
    whole page: active mentor links, upcoming media content, community
    partners and impact projects. Use with
    select_related("created_by", "updated_by", "sponsor_company") and pass
    get_ig_list_context(page) as the serializer context.
    """
    from datetime import date
    from django.db.models import Prefetch
    from db.community_partner import IgCommunityPartnerLink
    from db.events import IgMediaContentLink
    from db.impact_project import ImpactProject, ImpactProjectUserLink

    return [
        _mentor_links_prefetch(),
        Prefetch(
            "media_content_links",
            queryset=IgMediaContentLink.objects.filter(
                media_content__deleted_at__isnull=True,
                media_content__date__gte=date.today(),
            ).select_related("media_content").order_by("media_content__date"),
            to_attr="upcoming_media_links",
        ),
        Prefetch(
            "community_partner_links",
            queryset=IgCommunityPartnerLink.objects.select_related("community_partner"),
            to_attr="partner_links",
        ),
        Prefetch(
            "impact_project_ig",
            queryset=ImpactProject.objects.select_related("created_by", "updated_by").prefetch_related(
                Prefetch(
                    "impact_project_user_link_project",
                    # Same team order the per-project query returned.
                    queryset=ImpactProjectUserLink.objects.select_related("user").order_by("user_id"),
                ),
                "impact_project_link_project",
            ),
        ),
    ]


def _ig_member_count():
    """Every user_ig_link row of the IG (any type, active or not), as
    InterestGroupSerializer.get_members counted. A per-row subquery, so the
    page's IGs are counted without loading their member links."""
    from django.db.models import IntegerField, OuterRef, Subquery
    from django.db.models.functions import Coalesce

    return Coalesce(
        Subquery(
            UserIgLink.objects.filter(ig_id=OuterRef("pk"))
            .order_by()
            .values("ig_id")
            .annotate(n=Count("id"))
            .values("n"),
            output_field=IntegerField(),
        ),
        0,
    )


def _cached_ig_list(key, build):
    try:
        data = cache.get(key)
    except Exception:
        data = None
    if data is None:
        data = build()
        try:
            cache.set(key, data, IG_LIST_CACHE_TTL)
        except Exception:
            pass
    return data


class InterestGroupListApi(APIView):
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Retrieve Interest Group List Api.",
        responses={200: InterestGroupSerializer},
    )
    def get(self, request):
        # Lead/mentor/thinktank emails are for logged-in users only. The two
        # audiences are cached under separate keys, so an anonymous request
        # can never be served a cached copy that still has emails in it.
        if JWTUtils.is_logged_in(request):
            data = _cached_ig_list("ig:list:dashboard:members", lambda: self._build(strip_emails=False))
        else:
            data = _cached_ig_list("ig:list:dashboard:anon", lambda: self._build(strip_emails=True))
        return CustomResponse(response={"interestGroup": data}).get_success_response()

    @staticmethod
    def _build(strip_emails=True):
        from utils.types import InterestGroupStatus
        ig = list(
            InterestGroup.objects.filter(status=InterestGroupStatus.ACTIVE.value)
            .select_related("created_by", "updated_by", "sponsor_company")
            .prefetch_related(*ig_serializer_prefetches())
            .annotate(members=_ig_member_count())
        )

        context = get_ig_list_context(ig)
        context["strip_emails"] = strip_emails
        serializer = InterestGroupSerializer(ig, many=True, context=context)
        return json.loads(json.dumps(serializer.data, default=str))


class PublicInterestGroupListApi(APIView):
    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Retrieve Public Interest Group List Api.",
        responses={200: PublicInterestGroupSerializer},
    )
    def get(self, request):
        return CustomResponse(
            response={"interestGroups": _cached_ig_list("ig:list:public", self._build)}
        ).get_success_response()

    @staticmethod
    def _build():
        from utils.types import InterestGroupStatus
        from django.db.models import Prefetch
        from db.impact_project import ImpactProject, ImpactProjectUserLink

        ig = list(
            InterestGroup.objects.filter(status=InterestGroupStatus.ACTIVE.value)
            .select_related("created_by", "updated_by")
            .prefetch_related(
                _mentor_links_prefetch(),
                Prefetch(
                    "impact_project_ig",
                    queryset=ImpactProject.objects.select_related("created_by", "updated_by").prefetch_related(
                        Prefetch(
                            "impact_project_user_link_project",
                            queryset=ImpactProjectUserLink.objects.select_related("user")
                        ),
                        "impact_project_link_project"
                    )
                )
            )
            .annotate(members=_ig_member_count())
        )

        context = get_ig_list_context(ig)
        serializer = PublicInterestGroupSerializer(ig, many=True, context=context)
        return json.loads(json.dumps(serializer.data, default=str))

class InterestGroupMembershipAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Join Interest Group instantly.",
        responses={200: InterestGroupSerializer},
    )
    def post(self, request, pk):
        user_id = JWTUtils.fetch_user_id(request)

        ig = InterestGroup.objects.filter(id=pk, status='active').first()
        if not ig:
            return CustomResponse(general_message="Interest Group not found or inactive").get_failure_response()

        with transaction.atomic():
            existing_link = UserIgLink.objects.filter(
                user_id=user_id,
                ig_id=pk,
                assignment_type=UserIgLink.AssignmentType.LEARNER
            ).first()

            if existing_link and existing_link.is_active:
                return CustomResponse(general_message="Already joined this Interest Group").get_success_response()

            active_learner_ig_count = UserIgLink.objects.filter(
                user_id=user_id,
                assignment_type=UserIgLink.AssignmentType.LEARNER,
                is_active=True
            ).count()

            # Enforce the level-based learner IG limit (3, or 6 from level 5).
            # Also applies when re-activating an old link, so leaving and
            # re-joining can't push a user past the limit.
            max_igs = get_max_interest_groups(user_id)
            if active_learner_ig_count >= max_igs:
                return CustomResponse(
                    general_message=f"Cannot join more than {max_igs} interest groups"
                ).get_failure_response()

            if existing_link:
                existing_link.is_active = True
                existing_link.unassigned_at = None
                existing_link.assigned_by_id = user_id
                existing_link.save(update_fields=["is_active", "unassigned_at", "assigned_by"])
            else:
                UserIgLink.objects.create(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    ig_id=pk,
                    assignment_type=UserIgLink.AssignmentType.LEARNER,
                    is_active=True,
                    assigned_by_id=user_id,
                    created_by_id=user_id,
                )

            # ensure level-1 IG link exists
            level_1 = Level.objects.filter(level_order=1).first()
            if level_1:
                UserIgLvlLink.objects.get_or_create(
                    user_id=user_id,
                    ig_id=pk,
                    defaults={
                        "id": uuid.uuid4(),
                        "level_id": level_1.id,
                        "created_by_id": user_id,
                        "updated_by_id": user_id,
                    },
                )

        return CustomResponse(general_message="Joined Interest Group successfully").get_success_response()

    @extend_schema(
        tags=['Dashboard - Ig'],
        description="Leave Interest Group instantly.",
        responses={200: InterestGroupSerializer},
    )
    def delete(self, request, pk):
        user_id = JWTUtils.fetch_user_id(request)

        link = UserIgLink.objects.filter(
            user_id=user_id,
            ig_id=pk,
            assignment_type=UserIgLink.AssignmentType.LEARNER
        ).first()

        if not link or not link.is_active:
            return CustomResponse(general_message="Already left this Interest Group").get_success_response()

        link.is_active = False
        link.unassigned_at = DateTimeUtils.get_current_utc_time()
        link.save(update_fields=["is_active", "unassigned_at"])

       
        return CustomResponse(general_message="Left Interest Group successfully").get_success_response()