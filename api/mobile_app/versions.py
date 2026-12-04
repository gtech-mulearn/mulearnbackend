"""Mobile app version settings, per platform.

- min_version: installs below it must update before they can use the app.
- latest_version: installs below it are offered an update.
- store_url: where the app sends users to update.

Kept in the system_setting key/value table (keys app_<platform>_<field>, the
same way grit_meter_enabled is kept), so there is no migration. An unset value
has no row and reads as "".

Read publicly by the app at GET /api/v1/app/version/ (cached under CACHE_KEY)
and edited by Admins at /api/v1/dashboard/feature/app-version/.
"""
import re

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction

from db.settings import SystemSetting
from utils.utils import DateTimeUtils

PLATFORMS = ("android", "ios")
FIELDS = ("min_version", "latest_version", "store_url")
VERSION_FIELDS = ("min_version", "latest_version")

# The public GET has exactly one possible answer: one fixed key, cleared on save.
CACHE_KEY = "app:version"
CACHE_TTL = 60 * 5

# system_setting.value is varchar(100).
MAX_VALUE_LENGTH = 100

# MAJOR.MINOR.PATCH, digits only (no "v" prefix, pre-release or build suffix).
_VERSION_RE = re.compile(r"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})")
_URL_VALIDATOR = URLValidator(schemes=["http", "https"])

_PLATFORM_NAMES = {"android": "Android", "ios": "iOS"}
_FIELD_NAMES = {
    "min_version": "minimum version",
    "latest_version": "latest version",
    "store_url": "store link",
}


def setting_key(platform: str, field: str) -> str:
    """system_setting key, e.g. app_android_min_version."""
    return f"app_{platform}_{field}"


ALL_KEYS = [setting_key(p, f) for p in PLATFORMS for f in FIELDS]


def get_app_versions() -> dict:
    """{"android": {"min_version", "latest_version", "store_url"}, "ios": {...}},
    with "" for anything unset."""
    stored = dict(
        SystemSetting.objects.filter(key__in=ALL_KEYS).values_list("key", "value")
    )
    return {
        platform: {field: stored.get(setting_key(platform, field)) or "" for field in FIELDS}
        for platform in PLATFORMS
    }


def parse_version(value: str):
    """(major, minor, patch) for a MAJOR.MINOR.PATCH string, else None."""
    match = _VERSION_RE.fullmatch(value or "")
    return tuple(int(part) for part in match.groups()) if match else None


def _store_url_error(value: str):
    if len(value) > MAX_VALUE_LENGTH:
        return f"must be at most {MAX_VALUE_LENGTH} characters"
    try:
        _URL_VALIDATOR(value)
    except ValidationError:
        return "must be a link starting with https:// or http://"
    return None


def validate_update(data, current: dict):
    """Check an update body against the stored settings.

    `data` is {"android": {...}, "ios": {...}}; either platform, and any field
    within one, may be left out to keep its stored value. "" (or null) unsets a
    field. Values are trimmed.

    Returns (changes, general, fields):
    - changes: {setting key: new value} for values that differ from `current`
      ("" means delete the row),
    - general: readable error sentences (empty when the body is valid),
    - fields: the same errors as {platform: {field: [error]}}.
    """
    general, fields = [], {}

    def fail(platform, field, text):
        general.append(text)
        if platform and field:
            fields.setdefault(platform, {}).setdefault(field, []).append(text)

    if not isinstance(data, dict) or not data:
        fail(None, None, 'Send the settings to change, e.g. {"android": {"latest_version": "1.4.0"}}.')
        return {}, general, fields

    unknown = [str(key) for key in data if key not in PLATFORMS]
    if unknown:
        fail(None, None, f"Unknown platform: {', '.join(unknown)}. Use android or ios.")

    changes = {}
    for platform in PLATFORMS:
        if platform not in data:
            continue
        name = _PLATFORM_NAMES[platform]
        body = data[platform]
        if not isinstance(body, dict):
            fail(None, None, f"{name} settings must be an object.")
            continue
        unknown = [str(key) for key in body if key not in FIELDS]
        if unknown:
            fail(None, None, f"Unknown {name} field: {', '.join(unknown)}. Use {', '.join(FIELDS)}.")

        merged = dict(current[platform])
        for field in FIELDS:
            if field not in body:
                continue
            value = body[field]
            label = f"{name} {_FIELD_NAMES[field]}"
            if value is None:
                value = ""
            if not isinstance(value, str):
                fail(platform, field, f"{label} must be text.")
                continue
            value = value.strip()
            if value and field in VERSION_FIELDS and parse_version(value) is None:
                fail(platform, field, f"{label} must be MAJOR.MINOR.PATCH, like 1.4.0.")
                continue
            if value and field == "store_url":
                problem = _store_url_error(value)
                if problem:
                    fail(platform, field, f"{label} {problem}.")
                    continue
            merged[field] = value
            if value != current[platform][field]:
                changes[setting_key(platform, field)] = value

        # Compare the values the platform would end up with, so changing only
        # one of the two is checked against the stored other one.
        if not any(f in fields.get(platform, {}) for f in VERSION_FIELDS):
            lowest = parse_version(merged["min_version"])
            latest = parse_version(merged["latest_version"])
            if lowest and latest and lowest > latest:
                fail(
                    platform,
                    "min_version",
                    f"{name} minimum version ({merged['min_version']}) can't be above "
                    f"the latest version ({merged['latest_version']}).",
                )

    return changes, general, fields


def clear_cache() -> None:
    try:
        cache.delete(CACHE_KEY)
    except Exception:
        # A cache outage must not fail the save; the entry expires in CACHE_TTL.
        pass


def save_app_versions(changes: dict) -> None:
    """Write validated changes (from validate_update) and clear the public cache."""
    now = DateTimeUtils.get_current_utc_time()
    with transaction.atomic():
        for key, value in changes.items():
            if not value:
                SystemSetting.objects.filter(key=key).delete()
                continue
            setting, created = SystemSetting.objects.get_or_create(
                key=key,
                defaults={"value": value, "created_at": now, "updated_at": now},
            )
            if not created:
                setting.value = value
                setting.updated_at = now
                setting.save(update_fields=["value", "updated_at"])
        # Clear only once the change is committed: clearing inside the open
        # transaction would let a concurrent reader re-cache the old values.
        transaction.on_commit(clear_cache)
