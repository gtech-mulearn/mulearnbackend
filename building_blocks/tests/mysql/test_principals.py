"""principal_of() reads grants from user_role_link (issue 0027), and gives every active user MEMBER.

Only active, verified, unrevoked links authorize, and only an active user's. The rows are written
with SQL, because the role links are read-only here and building_blocks may not import the legacy
models.
"""

import uuid

import pytest
from django.conf import settings
from django.db import connection

from building_blocks import clock
from building_blocks.authz.core import GLOBAL_SCOPE, IG_SCOPE, MEMBER, Grant, load_grants
from building_blocks.authz.models import RoleLinkRow, RoleRow, UserRow

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

ADMIN = settings.SYSTEM_ADMIN_ID  # the seeded user


def insert(table, **values):
    columns = ", ".join(f"`{column}`" for column in values)
    marks = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", list(values.values()))


def a_role(title):
    role_id = str(uuid.uuid4())
    now = clock.now()
    insert("role", id=role_id, title=title, updated_by=ADMIN, updated_at=now, created_by=ADMIN, created_at=now)
    return role_id


def an_interest_group():
    ig_id = str(uuid.uuid4())
    now = clock.now()
    suffix = ig_id[:8]
    insert(
        "interest_group",
        id=ig_id,
        name=f"Probe {suffix}",
        code=suffix,
        updated_by=ADMIN,
        updated_at=now,
        created_by=ADMIN,
        created_at=now,
    )
    return ig_id


def a_user(**standing):
    user_id = str(uuid.uuid4())
    insert(
        "user",
        id=user_id,
        muid=f"probe-{user_id[:8]}@mulearn",
        full_name="Probe",
        email=f"probe-{user_id[:8]}@example.com",
        created_at=clock.now(),
        **standing,
    )
    return user_id


MEMBER_GRANT = Grant(role=MEMBER, scope_type=GLOBAL_SCOPE, scope_id="", status="verified")


def link(user_id, role_id, *, ig_id=None, verified=True, is_active=True, revoked=False):
    insert(
        "user_role_link",
        id=str(uuid.uuid4()),
        user_id=user_id,
        role_id=role_id,
        ig_id=ig_id,
        verified=verified,
        is_active=is_active,
        revoked_at=clock.now() if revoked else None,
        created_by=ADMIN,
        created_at=clock.now(),
    )


def test_only_active_verified_unrevoked_links_are_grants():
    user = a_user()
    suffix = user[:8]
    appraiser, mentor, admin, lead, intern = (
        a_role(f"{name} {suffix}") for name in ("Appraiser", "Mentor", "Admins", "Lead", "Intern")
    )
    ig = an_interest_group()
    link(user, appraiser)
    link(user, mentor, ig_id=ig)
    link(user, mentor, ig_id=ig)  # a duplicate link is one grant
    link(user, admin, verified=False)
    link(user, lead, is_active=False)
    link(user, intern, revoked=True)
    link(a_user(), admin)  # someone else's

    assert load_grants(user) == (
        MEMBER_GRANT,
        Grant(role=f"Appraiser {suffix}", scope_type=GLOBAL_SCOPE, scope_id="", status="verified"),
        Grant(role=f"Mentor {suffix}", scope_type=IG_SCOPE, scope_id=ig, status="verified"),
    )


def test_an_active_user_without_links_is_a_member():
    assert load_grants(a_user()) == (MEMBER_GRANT,)


def test_a_mulearner_link_is_the_member_grant_once():
    user = a_user()
    # role.title is UNIQUE, and the schema may already seed the role.
    link(user, RoleRow.objects.filter(title=MEMBER).values_list("id", flat=True).first() or a_role(MEMBER))
    assert load_grants(user) == (MEMBER_GRANT,)


@pytest.mark.parametrize(
    "standing",
    [
        {"suspended_at": "2026-12-01 09:00:00", "suspended_by": ADMIN},
        {"suspended_at": "2026-12-01 09:00:00"},
        {"suspended_by": ADMIN},  # either column suspends, as for the legacy ActiveUserManager
        {"deleted_at": "2026-12-01 09:00:00", "deleted_by": ADMIN},
    ],
)
def test_a_suspended_or_deleted_user_holds_no_grant(standing):
    user = a_user(**standing)
    link(user, a_role(f"Appraiser {user[:8]}"))
    assert load_grants(user) == ()


def test_an_unknown_user_holds_no_grant():
    assert load_grants(str(uuid.uuid4())) == ()


def test_the_role_links_and_users_map_every_column_they_read():
    # MySQL refuses the SELECT if a mapped column is missing.
    list(RoleLinkRow.objects.select_related("role")[:1])
    list(UserRow.objects.all()[:1])
