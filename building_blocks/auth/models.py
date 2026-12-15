"""The service_client table (issue 0089). db-scripts owns the DDL."""

from django.db import models


class ServiceClient(models.Model):
    """A machine caller of the internal API, such as the Discord bot (building_blocks/auth/service_clients.py).

    Only hashes of secrets are stored. During a rotation previous_secret_hash stays valid until
    previous_valid_until. scopes and act_as are lists of strings.
    """

    id = models.CharField(max_length=36, primary_key=True)
    name = models.CharField(max_length=64, unique=True)
    secret_hash = models.CharField(max_length=255)
    previous_secret_hash = models.CharField(max_length=255, null=True)
    previous_valid_until = models.DateTimeField(null=True)
    scopes = models.JSONField()
    act_as = models.JSONField()
    quota_per_minute = models.IntegerField(default=600)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "service_client"
