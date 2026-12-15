"""Read-only mappings of the rows principal_of() reads grants from (issue 0027): a user's standing
and their role links.

identity_access will own user, user_role_link and role, and offer grants through its public.py
(Phase 5). Until then building_blocks reads the columns it needs and never writes: every model here
is listed under [reads] in tests/architecture/allowlists/legacy_writers.toml.
"""

from django.db import models

from building_blocks.persistence.read_only import ReadOnlyModel


class UserRow(ReadOnlyModel):
    """A user's standing. Only an active user holds grants: one neither suspended nor deleted.

    Suspended means either suspension column is set, as for the legacy ActiveUserManager
    (db/managers/user_manager.py)."""

    id = models.CharField(primary_key=True, max_length=36)
    # The member a service client acts for is named by their Discord id (building_blocks/api/service_authentication.py).
    discord_id = models.CharField(max_length=36, null=True)
    suspended_at = models.DateTimeField(null=True)
    suspended_by = models.CharField(max_length=36, null=True)
    deleted_at = models.DateTimeField(null=True)

    class Meta:
        managed = False
        db_table = "user"


class RoleRow(ReadOnlyModel):
    id = models.CharField(primary_key=True, max_length=36)
    title = models.CharField(max_length=75, unique=True)

    class Meta:
        managed = False
        db_table = "role"


class RoleLinkRow(ReadOnlyModel):
    """A user's role, global or scoped to an interest group. Only an active, verified, unrevoked link
    authorizes anything."""

    id = models.CharField(primary_key=True, max_length=36)
    user_id = models.CharField(max_length=36)
    role = models.ForeignKey(RoleRow, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+")
    ig_id = models.CharField(max_length=36, null=True)
    verified = models.BooleanField()
    is_active = models.BooleanField()
    revoked_at = models.DateTimeField(null=True)

    class Meta:
        managed = False
        db_table = "user_role_link"
