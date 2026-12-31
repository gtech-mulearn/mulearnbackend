import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models

from db.organization import Organization
from db.task import InterestGroup
from db.user import User
from decouple import config as decouple_config


class ImpactProject(models.Model):
    class ProjectType(models.TextChoices):
        TECH = "TECH", "Tech"
        NON_TECH = "NON_TECH", "Non-tech"
        MIXED = "MIXED", "Mixed"

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    ig = models.ForeignKey(InterestGroup, on_delete=models.CASCADE, db_column="ig_id",
                           related_name="impact_project_ig")
    title = models.CharField(max_length=200)
    description = models.TextField()
    # Campus columns: NULL for IG-level projects.
    org = models.ForeignKey(Organization, on_delete=models.PROTECT, null=True, blank=True, db_column="org_id",
                            related_name="impact_project_org")
    problem_statement = models.TextField(blank=True, null=True)
    project_type = models.CharField(max_length=10, choices=ProjectType.choices, blank=True, null=True)
    work_summary = models.TextField(blank=True, null=True)
    beneficiaries = models.CharField(max_length=255, blank=True, null=True)
    beneficiary_count = models.IntegerField(blank=True, null=True)
    reach = models.CharField(max_length=30, blank=True, null=True)  # Phase 2, stored only
    updated_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="updated_by",
                                   related_name="impact_project_updated_by")
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, on_delete=models.SET(settings.SYSTEM_ADMIN_ID), db_column="created_by",
                                   related_name="impact_project_created_by")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = "impact_project"

    @property
    def image(self):
        fs = FileSystemStorage()
        path = f"impact_project/image/{self.id}.png"
        if fs.exists(path):
            return f"{decouple_config('BE_DOMAIN_NAME')}{fs.url(path)}"


class ImpactProjectUserLink(models.Model):
    # MySQL ENUMs in the DB: values must match exactly.
    class UserType(models.TextChoices):
        LEAD = "LEAD", "Lead"
        CORE_TEAM = "CORE_TEAM", "Core Team"
        CONTRIBUTOR = "CONTRIBUTOR", "Contributor"

    class ContributionType(models.TextChoices):
        TECH = "TECH", "Tech"
        DESIGN = "DESIGN", "Design"
        CONTENT = "CONTENT", "Content"
        MARKETING = "MARKETING", "Marketing"
        RESEARCH = "RESEARCH", "Research"
        OTHER = "OTHER", "Other"

    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    project = models.ForeignKey(ImpactProject, on_delete=models.CASCADE, db_column="project_id",
                                related_name="impact_project_user_link_project")
    user = models.ForeignKey(User, on_delete=models.CASCADE, db_column="user_id",
                             related_name="impact_project_user_link_user")
    # Being replaced by user_type (LEAD). Until a later alter drops it, writers
    # keep both in step: is_lead = (user_type == LEAD).
    is_lead = models.BooleanField(default=False)
    user_type = models.CharField(max_length=20, choices=UserType.choices, blank=True, null=True)
    contribution_type = models.CharField(max_length=20, choices=ContributionType.choices, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = "impact_project_user_link"

class ImpactProjectLink(models.Model):
    id = models.CharField(primary_key=True, max_length=36, default=uuid.uuid4)
    project = models.ForeignKey(ImpactProject, on_delete=models.CASCADE, db_column="project_id",
                                related_name="impact_project_link_project")
    label = models.CharField(max_length=50)
    url = models.URLField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = "impact_project_link"