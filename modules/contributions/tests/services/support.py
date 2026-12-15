"""Helpers the ledger command tests share: rows inserted with SQL, and what to read back."""

import uuid

from django.conf import settings
from django.db import connection

from building_blocks import clock
from building_blocks.authz.core import GLOBAL_SCOPE, Grant, Principal, load_grants
from building_blocks.messaging.models import OutboxEvent
from modules.contributions.data.models import LedgerEntryRow, WalletRow

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user


def insert(table, **values):
    columns = ", ".join(f"`{column}`" for column in values)
    marks = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", list(values.values()))


def audit():
    now = clock.now()
    return {"updated_by": ADMIN, "updated_at": now, "created_by": ADMIN, "created_at": now}


def a_user():
    user_id = str(uuid.uuid4())
    insert(
        "user",
        id=user_id,
        muid=f"probe-{user_id[:8]}@mulearn",
        full_name="Probe",
        email=f"probe-{user_id[:8]}@example.com",
        created_at=clock.now(),
    )
    return user_id


def a_member():
    """A principal as principal_of() would load it: the member grant every active user holds."""
    user_id = a_user()
    return Principal(user_id, load_grants(user_id))


def holding(role, scope_type=GLOBAL_SCOPE, scope_id=""):
    """A principal with one verified grant besides the member grant every active user holds."""
    user_id = a_user()
    return Principal(user_id, (*load_grants(user_id), Grant(role, scope_type, scope_id, "verified")))


def balance(user_id):
    return WalletRow.objects.get(user_id=user_id).karma


def entries(user_id):
    return list(LedgerEntryRow.objects.filter(user_id=user_id).order_by("id"))


def events(subject):
    return list(OutboxEvent.objects.filter(subject=subject).order_by("id").values_list("type", "envelope"))
