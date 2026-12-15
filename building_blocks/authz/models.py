"""Read-only mappings of role links, which principal_of() reads grants from (issue 0027).

identity_access will own user_role_link and role, and offer grants through its public.py (Phase 5).
Until then building_blocks reads the columns it needs and never writes: both models are listed under
[reads] in tests/architecture/allowlists/legacy_writers.toml.
"""

from django.db import models

from building_blocks.persistence.read_only import ReadOnlyModel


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
