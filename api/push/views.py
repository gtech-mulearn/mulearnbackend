"""
/api/v1/push/  (docs/push-notifications.md, "API")

Learner endpoints are cheap by design: device registration is one upsert and
writes last_seen_at at most once an hour; nothing here sends a push inline.
Admin endpoints require a verified Admin or a user/role granted the
`Push Notifications` dynamic capability; changing engine settings needs a
verified Admin.
"""
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.views import APIView

from api.notification import audit
from api.notification.audit import AuditSpec
from api.push import audience as push_audience
from api.push import config as push_config
from api.push import fcm
from api.push.policy import zone
from db.push import (
    PushCampaign,
    PushDeliveryLog,
    UserPushDevice,
    UserPushPreference,
)
from utils.permission import (
    CustomizePermission,
    JWTUtils,
    capability_required,
    verified_role_required,
)
from utils.response import CustomResponse
from utils.types import ManagementType, OrganizationType, RoleType

SEEN_WRITE_INTERVAL = timedelta(hours=1)
PLATFORMS = {c.value for c in UserPushDevice.Platform}


def _now():
    return datetime.now(dt_timezone.utc)


def _fail(message, code=400):
    return CustomResponse(general_message=message).get_failure_response(http_status_code=code)


def _ok(response=None, message=None):
    return CustomResponse(
        general_message=message or [], response=response or {}
    ).get_success_response()


def _valid_tz(name):
    if not name:
        return None
    return name if zone(name, fallback="UTC").key == name else None


class DeviceAPI(APIView):
    permission_classes = [CustomizePermission]

    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        token = (request.data.get("token") or "").strip()
        platform = (request.data.get("platform") or "").strip().lower()
        if not token or len(token) > 255:
            return _fail("A device token is required.")
        if platform not in PLATFORMS:
            return _fail(f"platform must be one of {sorted(PLATFORMS)}.")
        app_version = (request.data.get("app_version") or "")[:20] or None
        tz = _valid_tz((request.data.get("timezone") or "").strip())
        now = _now()

        device = UserPushDevice.objects.filter(token=token).first()
        if device is None:
            try:
                with transaction.atomic():
                    UserPushDevice.objects.create(
                        user_id=user_id, token=token, platform=platform,
                        app_version=app_version, timezone=tz,
                        is_active=True, last_seen_at=now,
                    )
            except IntegrityError:
                # Registered concurrently by a parallel request: fall through
                # to the update below.
                device = UserPushDevice.objects.filter(token=token).first()
        if device is not None:
            changed = {}
            # A token belongs to whoever registered it last (shared phones).
            if device.user_id != user_id:
                changed["user_id"] = user_id
            if not device.is_active:
                changed.update(is_active=True, failure_count=0)
            if device.app_version != app_version:
                changed["app_version"] = app_version
            if tz and device.timezone != tz:
                changed["timezone"] = tz
            if now - device.last_seen_at >= SEEN_WRITE_INTERVAL or changed:
                changed["last_seen_at"] = now
            if changed:
                UserPushDevice.objects.filter(id=device.id).update(**changed, updated_at=now)
        return _ok({"registered": True})

    def delete(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        token = (request.data.get("token") or request.query_params.get("token") or "").strip()
        if not token:
            return _fail("A device token is required.")
        UserPushDevice.objects.filter(token=token, user_id=user_id).update(is_active=False)
        return _ok({"unregistered": True})


class OpenedAPI(APIView):
    """The app reports a tapped push: feeds the fatigue rule and stats."""

    permission_classes = [CustomizePermission]

    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        key = (request.data.get("dedupe_key") or "").strip()
        if not key:
            return _fail("dedupe_key is required.")
        PushDeliveryLog.objects.filter(
            user_id=user_id, dedupe_key=key, opened_at__isnull=True
        ).update(opened_at=_now())
        return _ok()


PREF_FIELDS = ("push_enabled", "engagement_enabled", "muted_categories",
               "quiet_start", "quiet_end", "timezone")


def _pref_dict(pref, defaults):
    if pref is None:
        return {
            "push_enabled": True,
            "engagement_enabled": True,
            "muted_categories": [],
            "quiet_start": defaults["default_quiet_start"],
            "quiet_end": defaults["default_quiet_end"],
            "timezone": defaults["default_timezone"],
        }
    return {f: getattr(pref, f) for f in PREF_FIELDS}


def _with_quiet_flag(prefs):
    """The stored hours plus quiet_hours_enabled. Equal hours mean no quiet
    hours (policy.in_quiet_hours), so the flag needs no column of its own."""
    return {**prefs, "quiet_hours_enabled": prefs["quiet_start"] != prefs["quiet_end"]}


class PreferenceAPI(APIView):
    permission_classes = [CustomizePermission]

    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        g = push_config.get_config()["global"]
        pref = UserPushPreference.objects.filter(user_id=user_id).first()
        return _ok(_with_quiet_flag(_pref_dict(pref, g)))

    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        g = push_config.get_config()["global"]
        data = request.data
        current = _pref_dict(UserPushPreference.objects.filter(user_id=user_id).first(), g)
        for flag in ("push_enabled", "engagement_enabled", "quiet_hours_enabled"):
            if flag in data and not isinstance(data[flag], bool):
                return _fail(f"{flag} must be true or false.")
        for flag in ("push_enabled", "engagement_enabled"):
            if flag in data:
                current[flag] = data[flag]
        # Turning quiet hours off stores equal hours (keeping the start hour);
        # turning them back on restores the defaults. Hours sent in the same
        # request are applied after this and win.
        quiet = data.get("quiet_hours_enabled")
        if quiet is False:
            current["quiet_end"] = current["quiet_start"]
        elif quiet is True and current["quiet_start"] == current["quiet_end"]:
            current["quiet_start"] = int(g["default_quiet_start"])
            current["quiet_end"] = int(g["default_quiet_end"])
        if "muted_categories" in data:
            muted = data["muted_categories"]
            if not isinstance(muted, list) or not all(isinstance(c, str) for c in muted):
                return _fail("muted_categories must be a list of category names.")
            current["muted_categories"] = sorted(set(muted))[:20]
        for hour in ("quiet_start", "quiet_end"):
            if hour in data:
                if not isinstance(data[hour], int) or not 0 <= data[hour] <= 23:
                    return _fail(f"{hour} must be an hour from 0 to 23.")
                current[hour] = data[hour]
        if "timezone" in data:
            tz = _valid_tz(data["timezone"])
            if not tz:
                return _fail("timezone must be an IANA name like Asia/Kolkata.")
            current["timezone"] = tz
        if quiet is True and current["quiet_start"] == current["quiet_end"]:
            return _fail("Quiet hours need different start and end hours.")
        UserPushPreference.objects.update_or_create(user_id=user_id, defaults=current)
        return _ok(_with_quiet_flag(current), "Notification settings saved.")


# ── Admin ────────────────────────────────────────────────────────────────────

GLOBAL_LIMITS = {
    "daily_cap": (0, 50),
    "engagement_daily_cap": (0, 10),
    "max_per_minute": (60, 60000),
    "default_quiet_start": (0, 23),
    "default_quiet_end": (0, 23),
    "nudge_window_start": (0, 23),
    "nudge_window_end": (1, 24),
    "fatigue_lookback_days": (1, 60),
    "max_backoff_days": (1, 60),
    "chunk_size": (50, 5000),
}


class _ConfigError(Exception):
    """A settings change failed validation; the whole PATCH is rolled back."""


class AdminConfigAPI(APIView):
    permission_classes = [CustomizePermission]

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def get(self, request):
        config = push_config.get_config()
        from api.notification.types import TYPE_META

        types = {
            str(getattr(t, "value", t)): push_config.push_allowed_for_type(
                config, str(getattr(t, "value", t)), meta.eligible)
            for t, meta in TYPE_META.items() if "PUSH" in meta.eligible
        }
        return _ok({
            "configured": fcm.is_configured(),
            "global": config["global"],
            "rules": config["rules"],
            "types": types,
            # The range PATCH accepts for each numeric global setting, so
            # editors bound their inputs by the same rule the server checks.
            "limits": {k: [lo, hi] for k, (lo, hi) in GLOBAL_LIMITS.items()},
        })

    @verified_role_required([RoleType.ADMIN.value])
    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        try:
            with transaction.atomic():
                self._apply_patch(request.data, user_id)
        except _ConfigError as e:
            return _fail(str(e))
        return self.get(request)

    @staticmethod
    def _apply_patch(data, user_id):
        """Validate and save every section, or raise _ConfigError (nothing kept)."""
        old, new = {}, {}

        def save(key, patch, drop=()):
            before = _stored(key)
            merged = {k: v for k, v in {**before, **patch}.items() if k not in drop}
            if merged == before:
                return
            old[key] = before
            push_config.set_config(key, merged, user_id)
            new[key] = _stored(key)

        if "global" in data:
            patch = data["global"]
            if not isinstance(patch, dict):
                raise _ConfigError("global must be an object.")
            clean = {}
            for k, v in patch.items():
                if k == "kill_switch":
                    if not isinstance(v, bool):
                        raise _ConfigError("kill_switch must be true or false.")
                    clean[k] = v
                elif k == "default_timezone":
                    if not _valid_tz(v):
                        raise _ConfigError("default_timezone must be an IANA name.")
                    clean[k] = v
                elif k in GLOBAL_LIMITS:
                    lo, hi = GLOBAL_LIMITS[k]
                    if not isinstance(v, int) or not lo <= v <= hi:
                        raise _ConfigError(f"{k} must be a whole number from {lo} to {hi}.")
                    clean[k] = v
                else:
                    raise _ConfigError(f"Unknown setting: {k}.")
            _check_hour_ranges(clean)
            save("global", clean)
        if "rules" in data:
            rules = data["rules"]
            if not isinstance(rules, dict):
                raise _ConfigError("rules must be an object.")
            for key, patch in rules.items():
                default = push_config.DEFAULT_RULES.get(key)
                if default is None or not isinstance(patch, dict):
                    raise _ConfigError(f"Unknown rule: {key}.")
                for k, v in patch.items():
                    if k == "variants":
                        error = push_config.validate_variants(key, v)
                        if error:
                            raise _ConfigError(error)
                    elif k in push_config.legacy_copy_keys(key):
                        # Single copy from before versions; still honoured.
                        if not isinstance(v, str):
                            raise _ConfigError(f"{key}.{k} must be text.")
                    elif k not in default:
                        raise _ConfigError(f"Unknown setting for {key}: {k}.")
                    elif type(v) is not type(default[k]):
                        raise _ConfigError(f"{key}.{k} has the wrong type.")
                # Saved versions replace any old single copy.
                drop = push_config.LEGACY_COPY_KEYS if "variants" in patch else ()
                save(f"rule:{key}", patch, drop)
        if "types" in data:
            types = data["types"]
            if not isinstance(types, dict) or not all(isinstance(v, bool) for v in types.values()):
                raise _ConfigError("types must map notification types to true or false.")
            save("types", types)
        if new:
            audit.record(
                AuditSpec("PUSH_CONFIG_UPDATE", user_id, new_data=new, old_data=old),
                entity_name="push_config", entity_id="config",
            )


def _check_hour_ranges(clean):
    """Refuse hours a patch would leave unusable; untouched pairs aren't checked.

    Equal default quiet hours mean no quiet hours, and turning a person's
    quiet hours back on (PreferenceAPI) restores the defaults, which would
    then be refused. The reminder window doesn't wrap midnight
    (policy.nudge_hour), so it must end after it starts.
    """
    merged = {**push_config.DEFAULT_GLOBAL, **_stored("global"), **clean}
    quiet = ("default_quiet_start", "default_quiet_end")
    if any(k in clean for k in quiet) and merged[quiet[0]] == merged[quiet[1]]:
        raise _ConfigError("Default quiet hours need different start and end hours.")
    window = ("nudge_window_start", "nudge_window_end")
    if any(k in clean for k in window) and merged[window[1]] <= merged[window[0]]:
        raise _ConfigError("The reminder window must end after it starts.")


def _stored(key):
    from db.push import PushConfig

    row = PushConfig.objects.filter(key=key).first()
    return dict(row.value) if row else {}


def _campaign_dict(c):
    return {
        "id": c.id, "title": c.title, "body": c.body, "route": c.route,
        "audience": c.audience, "status": c.status,
        "scheduled_at": c.scheduled_at, "respect_quiet_hours": c.respect_quiet_hours,
        "target_count": c.target_count, "sent_count": c.sent_count,
        "skipped_count": c.skipped_count, "failed_count": c.failed_count,
        "created_at": c.created_at, "sent_at": c.sent_at,
        "created_by": c.created_by.full_name if c.created_by_id else None,
    }


def _route_ok(route):
    return route is None or (isinstance(route, str) and route.startswith("/") and len(route) <= 255)


class AdminCampaignAPI(APIView):
    permission_classes = [CustomizePermission]

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def get(self, request):
        rows = PushCampaign.objects.select_related("created_by").order_by("-created_at")[:100]
        return _ok({"campaigns": [_campaign_dict(c) for c in rows]})

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        d = request.data
        title = (d.get("title") or "").strip()
        body = (d.get("body") or "").strip()
        route = (d.get("route") or "").strip() or None
        if not 1 <= len(title) <= 100:
            return _fail("Title is required (up to 100 characters).")
        if not 1 <= len(body) <= 240:
            return _fail("Message is required (up to 240 characters).")
        if not _route_ok(route):
            return _fail("Link must be an app path like /events or /tasks.")
        try:
            aud = push_audience.validate(d.get("audience") or {"type": "all"})
        except push_audience.AudienceError as e:
            return _fail(str(e))
        scheduled_at = d.get("scheduled_at")
        when = None
        if scheduled_at:
            try:
                when = datetime.fromisoformat(str(scheduled_at).replace("Z", "+00:00"))
            except ValueError:
                return _fail("scheduled_at must be an ISO date-time.")
            if when.tzinfo is None:
                return _fail("scheduled_at must include a time zone.")
            if when < _now() - timedelta(minutes=1):
                return _fail("scheduled_at is in the past.")
        respect_quiet_hours = bool(d.get("respect_quiet_hours", True))
        with transaction.atomic():
            campaign = PushCampaign.objects.create(
                title=title, body=body, route=route, audience=aud,
                status="scheduled" if when else "draft",
                scheduled_at=when,
                respect_quiet_hours=respect_quiet_hours,
                target_count=push_audience.count(aud),
                created_by_id=user_id,
            )
            audit.record(
                AuditSpec(
                    "PUSH_CAMPAIGN_CREATE", user_id,
                    new_data={
                        "title": title, "body": body, "route": route, "audience": aud,
                        "scheduled_at": when.isoformat() if when else None,
                        "respect_quiet_hours": respect_quiet_hours,
                    },
                    audience_size=campaign.target_count,
                    title=campaign.title,
                ),
                entity_name="push_campaign", entity_id=campaign.id,
            )
        return _ok(_campaign_dict(campaign), "Campaign saved.")


class AdminCampaignDetailAPI(APIView):
    """One campaign by id. The list holds only the newest 100, while Sent
    history links to any campaign ever sent."""

    permission_classes = [CustomizePermission]

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def get(self, request, campaign_id):
        campaign = (
            PushCampaign.objects.select_related("created_by").filter(id=campaign_id).first()
        )
        if not campaign:
            return _fail("Campaign not found.", 404)
        return _ok({"campaign": _campaign_dict(campaign)})


class AdminCampaignActionAPI(APIView):
    permission_classes = [CustomizePermission]

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def post(self, request, campaign_id, action):
        user_id = JWTUtils.fetch_user_id(request)
        campaign = PushCampaign.objects.filter(id=campaign_id).first()
        if not campaign:
            return _fail("Campaign not found.", 404)
        if action == "send":
            if not fcm.is_configured():
                return _fail("Push is not configured on this server (FIREBASE_CREDENTIALS).")
            from mu_celery.push_tasks import start_campaign

            # The chunk task is queued on commit, so a failed log write rolls
            # back the status and nothing is ever queued.
            with transaction.atomic():
                if not start_campaign(campaign.id):
                    return _fail(f"This campaign is already {campaign.status}.")
                audit.record(
                    AuditSpec(
                        "PUSH_CAMPAIGN_SEND", user_id,
                        audience_size=campaign.target_count, title=campaign.title,
                    ),
                    entity_name="push_campaign", entity_id=campaign.id,
                )
            return _ok({"status": "sending"}, "Sending started.")
        if action == "cancel":
            with transaction.atomic():
                n = PushCampaign.objects.filter(
                    id=campaign.id, status__in=["draft", "scheduled", "sending"]
                ).update(status="cancelled")
                if not n:
                    return _fail(f"This campaign is already {campaign.status}.")
                audit.record(
                    AuditSpec(
                        "PUSH_CAMPAIGN_CANCEL", user_id,
                        audience_size=campaign.target_count, title=campaign.title,
                    ),
                    entity_name="push_campaign", entity_id=campaign.id,
                )
            return _ok({"status": "cancelled"}, "Campaign cancelled.")
        return _fail("Unknown action.", 404)


class AdminTestAPI(APIView):
    """Send a push to the admin's own devices, to check copy and links."""

    permission_classes = [CustomizePermission]

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        title = (request.data.get("title") or "Test push").strip()[:100]
        body = (request.data.get("body") or "Push notifications work on this device.").strip()[:240]
        route = (request.data.get("route") or "").strip() or None
        if not _route_ok(route):
            return _fail("Link must be an app path like /events or /tasks.")
        base = {"title": title, "body": body, "route": route}

        def log(outcome):
            audit.record(
                AuditSpec(
                    "PUSH_TEST_SEND", user_id,
                    new_data={**base, "outcome": outcome}, title=title,
                ),
                entity_name="push_test", entity_id=user_id,
            )

        if not fcm.is_configured():
            log({"error": "not configured"})
            return _fail("Push is not configured on this server (FIREBASE_CREDENTIALS).")
        from api.push import sender

        result = sender.deliver(
            [user_id], "test", "TEST",
            sender.Message(title=title, body=body, route=route),
            f"TEST:{_now():%Y%m%d%H%M%S}",
        )
        log(result.as_dict())
        if result.sent:
            return _ok(result.as_dict(), "Test push sent to your devices.")
        reason, message = _test_failure(result)
        return CustomResponse(
            general_message=message, response={**result.as_dict(), "reason": reason}
        ).get_failure_response()


def _test_failure(result):
    """Why a test push reached no phone: a code clients can branch on, and a
    sentence to show. The first cause that applies wins."""
    skipped = result.skipped or {}
    if skipped.get("skipped_disabled"):
        return "paused", (
            "Pushes are paused for everyone. Turn them back on in Push settings, "
            "then send the test again."
        )
    if result.retry_after:
        return "throttled", (
            "This minute's sending limit is used up. Try again in "
            f"{result.retry_after} seconds."
        )
    if skipped.get("no_device"):
        return "no_device", (
            "This account has no phone set up for pushes. Sign in to the app on "
            "a phone and allow notifications, then send the test again."
        )
    if result.failed:
        return "failed", (
            "Firebase refused the push to your phone. Try again, or sign in to "
            "the app again on the phone to refresh it."
        )
    return "unknown", "No push was sent. Try again in a minute."


class AdminStatsAPI(APIView):
    permission_classes = [CustomizePermission]

    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def get(self, request):
        days = min(max(int(request.query_params.get("days", 14) or 14), 1), 90)
        since = _now() - timedelta(days=days)
        rows = (
            PushDeliveryLog.objects.filter(created_at__gte=since)
            .values("source", "kind", "status")
            .annotate(n=Count("id"), opened=Count("id", filter=Q(opened_at__isnull=False)))
            .order_by("source", "kind", "status")
        )
        variants = (
            PushDeliveryLog.objects.filter(
                created_at__gte=since, status="sent", variant__isnull=False
            )
            .values("variant")
            .annotate(sent=Count("id"), opened=Count("id", filter=Q(opened_at__isnull=False)))
            .order_by("variant")
        )
        devices = UserPushDevice.objects.filter(is_active=True).aggregate(
            devices=Count("id"), users=Count("user_id", distinct=True)
        )
        return _ok({
            "days": days, "devices": devices, "rows": list(rows), "variants": list(variants),
        })


def _slice_page(qs, page_index: int, per_page: int):
    offset = (page_index - 1) * per_page
    rows = list(qs[offset : offset + per_page + 1])
    return rows[:per_page], len(rows) > per_page


class AdminAudienceOptionsAPI(APIView):
    """Paginated, searchable audience options scoped to Push Notifications access."""

    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=["Push"],
        description=(
            "Verified Admins and users granted the Push Notifications capability. "
            "Searchable, paginated options for a campaign audience. `muids` "
            "pages by keyset: pass the previous page's `nextCursor` as `after`."
        ),
        parameters=[
            OpenApiParameter("type", str, required=True, enum=["roles", "igs", "colleges", "muids"]),
            OpenApiParameter("search", str, description="Matches title/name, code, full name or muid."),
            OpenApiParameter("pageIndex", int, description="1-based page (default 1)."),
            OpenApiParameter("perPage", int, description="1-50 (default 25)."),
            OpenApiParameter("after", str, description="muids only: the previous page's nextCursor."),
        ],
        responses={
            200: inline_serializer(
                name="PushAudienceOptionsResponse",
                fields={
                    "options": serializers.ListField(
                        child=inline_serializer(
                            name="PushAudienceOption",
                            fields={"id": serializers.CharField(), "label": serializers.CharField()},
                        )
                    ),
                    "pagination": inline_serializer(
                        name="PushAudienceOptionsPagination",
                        fields={
                            "pageIndex": serializers.IntegerField(),
                            "perPage": serializers.IntegerField(),
                            "hasNext": serializers.BooleanField(),
                            "nextCursor": serializers.CharField(allow_null=True),
                        },
                    ),
                },
            )
        },
    )
    @capability_required(ManagementType.PUSH_NOTIFICATIONS.value)
    def get(self, request):
        from db.organization import Organization
        from db.task import InterestGroup
        from db.user import Role, User

        kind = (request.query_params.get("type") or "").strip()
        search = (request.query_params.get("search") or "").strip()
        after = (request.query_params.get("after") or "").strip()
        try:
            page_index = max(int(request.query_params.get("pageIndex", 1) or 1), 1)
        except ValueError:
            page_index = 1
        try:
            per_page = min(max(int(request.query_params.get("perPage", 25) or 25), 1), 50)
        except ValueError:
            per_page = 25

        next_cursor = None

        if kind == "roles":
            qs = Role.objects.all()
            if search:
                qs = qs.filter(title__icontains=search)
            # Titles are not unique; the audience is by title, so list each once.
            qs = qs.order_by("title").values_list("title", flat=True).distinct()
            rows, has_next = _slice_page(qs, page_index, per_page)
            options = [{"id": title, "label": title} for title in rows if title]
        elif kind == "igs":
            qs = InterestGroup.objects.all()
            if search:
                qs = qs.filter(name__icontains=search)
            qs = qs.order_by("name", "id").values_list("id", "name")
            rows, has_next = _slice_page(qs, page_index, per_page)
            options = [{"id": str(row_id), "label": name} for row_id, name in rows if name]
        elif kind == "colleges":
            qs = Organization.objects.filter(org_type=OrganizationType.COLLEGE.value)
            if search:
                qs = qs.filter(Q(title__icontains=search) | Q(code__icontains=search))
            qs = qs.order_by("title", "id").values_list("id", "title", "code")
            rows, has_next = _slice_page(qs, page_index, per_page)
            options = [
                {
                    "id": str(org_id),
                    "label": f"{title} ({code})" if code else title,
                }
                for org_id, title, code in rows
                if title
            ]
        elif kind == "muids":
            # Keyset pagination on the unique indexed `muid` column avoids
            # filesorts, COUNT(*), and deep OFFSET scans across 500k+ users.
            qs = User.objects.filter(muid__isnull=False).exclude(muid="")
            if search:
                qs = qs.filter(Q(full_name__icontains=search) | Q(muid__icontains=search))
            qs = qs.order_by("muid")
            if after:
                qs = qs.filter(muid__gt=after)
                rows = list(qs.values_list("muid", "full_name")[: per_page + 1])
                has_next = len(rows) > per_page
                rows = rows[:per_page]
            else:
                rows, has_next = _slice_page(
                    qs.values_list("muid", "full_name"), page_index, per_page
                )
            options = [
                {
                    "id": muid,
                    "label": f"{full_name} ({muid})" if full_name else muid,
                }
                for muid, full_name in rows
            ]
            if has_next and options:
                next_cursor = options[-1]["id"]
        else:
            return _fail("type must be one of roles, igs, colleges, muids.")

        return _ok({
            "options": options,
            "pagination": {
                "pageIndex": page_index,
                "perPage": per_page,
                "hasNext": has_next,
                "nextCursor": next_cursor,
            },
        })
