from datetime import datetime, timezone
import uuid

from django.db import models
from django.db import transaction
from django.db.models import Count
from rest_framework import serializers

from db.organization import (
    Organization,
    District,
    UnverifiedOrganization,
    UserOrganizationLink,
    Zone,
    State,
    OrgAffiliation,
    Department,
    OrgKarmaType,
    OrgKarmaLog,
    College,
)
from api.dashboard.campus.campus_score.org_move import move_campus_score_data
from api.dashboard.campus.dash_campus_helper import drop_campus_lead_if_moved, get_user_college_link
from utils.permission import JWTUtils
from utils.types import OrganizationType
from utils.utils import DateTimeUtils


class InstitutionSerializer(serializers.ModelSerializer):
    affiliation = serializers.ReadOnlyField(source="affiliation.title")
    district = serializers.ReadOnlyField(source="district.name", allow_null=True)
    zone = serializers.ReadOnlyField(source="district.zone.name", allow_null=True)
    state = serializers.ReadOnlyField(source="district.zone.state.name", allow_null=True)
    country = serializers.ReadOnlyField(source="district.zone.state.country.name", allow_null=True)
    # Read straight off the denormalised columns maintained by
    # mu_celery.org_aggregates_cron. Both keep their existing JSON keys - the
    # campus search page renders user_count as "N Members" and sorts on both -
    # but they are now plain column reads instead of a per-row COUNT query and a
    # correlated subquery.
    user_count = serializers.IntegerField(source="cached_member_count", read_only=True)
    total_karma = serializers.IntegerField(source="cached_total_karma", read_only=True)

    class Meta:
        model = Organization
        fields = [
            "id",
            "title",
            "code",
            "affiliation",
            "district",
            "zone",
            "state",
            "country",
            "user_count",
            "total_karma",
        ]


# class InstitutionSerializer(serializers.ModelSerializer):
#     affiliation = serializers.SlugRelatedField(
#         many=False, read_only=True, slug_field="title"
#     )
#
#     district = serializers.ReadOnlyField(source="district.name")
#     zone = serializers.ReadOnlyField(source="district.zone.name")
#     state = serializers.ReadOnlyField(source="district.zone.state.name")
#     country = serializers.ReadOnlyField(source="district.zone.state.country.name")
#     user_count = serializers.SerializerMethodField()
#
#     class Meta:
#         model = Organization
#         fields = [
#             "id",
#             "title",
#             "code",
#             "affiliation",
#             "org_type",
#             "district",
#             "zone",
#             "state",
#             "country",
#             "user_count",
#         ]
#
#     def get_user_count(self, obj):
#         return len({link.user for link in obj.user_organization_link_org.all()})


class StateSerializer(serializers.ModelSerializer):
    country = serializers.SlugRelatedField(
        many=False, read_only=True, slug_field="name"
    )

    class Meta:
        model = State
        fields = ["name", "country"]


class ZoneSerializer(serializers.ModelSerializer):
    state = StateSerializer(many=False, read_only=True)

    class Meta:
        model = Zone
        fields = ["name", "state"]


class DistrictSerializer(serializers.ModelSerializer):
    zone = ZoneSerializer(many=False, read_only=True)

    class Meta:
        model = District
        fields = ["name", "zone"]


class InstitutionCreateUpdateSerializer(serializers.ModelSerializer):
    district = serializers.CharField(required=True)

    class Meta:
        model = Organization
        fields = ["title", "code", "org_type", "affiliation", "district"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # An organisation that has no district can be edited without adding one.
        # New organisations need a district, and an existing one can't be removed.
        if self.instance is not None and self.instance.district_id is None:
            district = self.fields["district"]
            district.required = False
            district.allow_null = True
            district.allow_blank = True

    def validate(self, attrs):
        becomes_college = (
            self.instance is not None
            and self.instance.org_type != OrganizationType.COLLEGE.value
            and attrs.get("org_type") == OrganizationType.COLLEGE.value
        )
        if becomes_college and not attrs.get("district"):
            raise serializers.ValidationError(
                {"district": ["A college needs a district."]}
            )
        return attrs

    def create(self, validated_data):
        user_id = self.context.get("user_id")
        validated_data["id"] = str(uuid.uuid4())
        validated_data["created_by_id"] = user_id
        validated_data["updated_by_id"] = user_id
        orgobj = Organization.objects.create(**validated_data)
        if validated_data.get("org_type") == OrganizationType.COLLEGE.value:
            College.objects.create(
                org=orgobj, created_by_id=user_id, updated_by_id=user_id
            )
        return orgobj

    def update(self, instance, validated_data):
        user_id = self.context.get("user_id")
        
        old_org_type = instance.org_type
        new_org_type = validated_data.get("org_type", old_org_type)

        instance.title = validated_data.get("title", instance.title)
        instance.code = validated_data.get("code", instance.code)
        instance.org_type = new_org_type
        instance.affiliation = validated_data.get("affiliation", instance.affiliation)
        instance.district = validated_data.get("district", instance.district)
        instance.updated_by_id = user_id
        instance.save()

        if old_org_type != new_org_type:
            if new_org_type == OrganizationType.COLLEGE.value:
                College.objects.get_or_create(
                    org=instance, defaults={'created_by_id': user_id, 'updated_by_id': user_id}
                )
            elif old_org_type == OrganizationType.COLLEGE.value:
                College.objects.filter(org=instance).delete()

        return instance

    def validate_org_type(self, organization):
        if organization == OrganizationType.COLLEGE.value:
            affiliation = self.initial_data.get("affiliation")
            org_affiliation = OrgAffiliation.objects.filter(id=affiliation).first()

            if org_affiliation is None:
                raise serializers.ValidationError("Invalid organization affiliation")
        return organization

    def validate_district(self, value):
        if not value:  # only reaches here when the field allows it, see __init__
            return None

        district = District.objects.filter(id=value).first()

        if district is None:
            raise serializers.ValidationError("Invalid district")

        return district

    def validate_affiliation(self, affiliation_id):
        if self.initial_data.get("org_type") != OrganizationType.COLLEGE.value:
            return None
        return affiliation_id


class AffiliationSerializer(serializers.ModelSerializer):
    label = serializers.ReadOnlyField(source="title")
    value = serializers.ReadOnlyField(source="id")

    class Meta:
        model = OrgAffiliation
        fields = ["value", "label"]


class AffiliationCreateUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrgAffiliation
        fields = ["title"]

    def create(self, validated_data):
        user_id = self.context.get("user_id")
        validated_data["created_by_id"] = user_id
        validated_data["updated_by_id"] = user_id

        return OrgAffiliation.objects.create(**validated_data)

    def update(self, instance, validated_data):
        user_id = self.context.get("user_id")
        instance.title = validated_data.get("title", instance.title)
        instance.updated_by_id = user_id

        instance.save()
        return instance

    def validate_title(self, title):
        org_affiliation = OrgAffiliation.objects.filter(title=title).first()

        if org_affiliation:
            raise serializers.ValidationError("Affiliation already exist")

        return title


class DepartmentSerializer(serializers.ModelSerializer):
    title = serializers.CharField(required=True)
    id = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Department
        fields = ["id", "title"]

    def create(self, validated_data):
        user_id = JWTUtils.fetch_user_id(self.context.get("request"))
        validated_data["title"] = self.data.get("title")
        validated_data["updated_by_id"] = user_id
        validated_data["created_by_id"] = user_id

        return Department.objects.create(**validated_data)

    def update(self, instance, validated_data):
        updated_title = validated_data.get("title")
        instance.title = updated_title
        user_id = JWTUtils.fetch_user_id(self.context.get("request"))
        instance.updated_by_id = user_id
        instance.save()
        return instance


class InstitutionPrefillSerializer(serializers.ModelSerializer):
    affiliation_id = serializers.CharField(source="affiliation.id", allow_null=True)
    affiliation_name = serializers.CharField(source="affiliation.name", allow_null=True)
    district_id = serializers.CharField(source="district.id", allow_null=True)
    district_name = serializers.CharField(source="district.name", allow_null=True)
    zone_id = serializers.CharField(source="district.zone.id", allow_null=True)
    zone_name = serializers.CharField(source="district.zone.name", allow_null=True)
    state_id = serializers.CharField(source="district.zone.state.id", allow_null=True)
    state_name = serializers.CharField(
        source="district.zone.state.name", allow_null=True
    )
    country_id = serializers.CharField(
        source="district.zone.state.country.id", allow_null=True
    )
    country_name = serializers.CharField(
        source="district.zone.state.country.name", allow_null=True
    )

    class Meta:
        model = Organization
        fields = [
            "id",
            "title",
            "code",
            "affiliation_id",
            "affiliation_name",
            "district_id",
            "district_name",
            "zone_id",
            "zone_name",
            "state_id",
            "state_name",
            "country_id",
            "country_name",
        ]


class OrganizationMergerSerializer(serializers.Serializer):
    update_summary = serializers.SerializerMethodField()
    source_org = serializers.SlugRelatedField(
        slug_field="code",
        queryset=Organization.objects.all(),
        write_only=True,
        error_messages={
            "does_not_exist": "An organization with the given code doesn't exist",
        },
    )

    def validate_source_org(self, attrs):
        if self.instance.code == attrs.code:
            raise serializers.ValidationError(
                "You can't merge an organization into itself."
            )
        return super().validate(attrs)

    def get_update_summary(self, instance):
        update_summary = []

        # Simulate the transaction
        for relation in Organization._meta.related_objects:
            if isinstance(
                relation,
                (models.ForeignKey, models.OneToOneField, models.ManyToManyField),
            ):
                related_model = relation.related_model
                related_field_name = relation.field.name
            elif isinstance(relation, (models.ManyToOneRel, models.ManyToManyRel)):
                related_model = relation.related_model
                related_field_name = next(
                    (
                        field.name
                        for field in related_model._meta.fields
                        if isinstance(field, models.ForeignKey)
                        and field.related_model == Organization
                    ),
                    None,
                )
            else:
                continue

            if not related_field_name:
                continue

            if existing_relations := related_model.objects.filter(
                **{related_field_name: instance}
            ):
                update_summary.append(
                    {
                        "model": related_model._meta.model_name,
                        "field_name": related_field_name,
                        "count": existing_relations.count(),
                        "action": (
                            "delete"
                            if isinstance(
                                relation, (models.OneToOneField, models.OneToOneRel)
                            )
                            else "update"
                        ),
                        "instance_ids": list(
                            existing_relations.values_list("pk", flat=True)
                        ),
                    }
                )

        return update_summary

    def update(self, instance, validated_data):
        with transaction.atomic():
            source_org = validated_data["source_org"]
            # First: its monthly karma rows can't be moved by the loop below.
            move_campus_score_data(source_org, instance)

            for relation in Organization._meta.related_objects:
                # Determine related model and related field name
                if isinstance(
                    relation,
                    (models.ForeignKey, models.OneToOneField, models.ManyToManyField),
                ):
                    related_model = relation.related_model
                    related_field_name = relation.field.name
                elif isinstance(relation, (models.ManyToOneRel, models.ManyToManyRel)):
                    related_model = relation.related_model
                    # Find the related field in the related model that links back to Organization
                    related_field_name = next(
                        (
                            field.name
                            for field in related_model._meta.fields
                            if isinstance(field, models.ForeignKey)
                            and field.related_model == Organization
                        ),
                        None,
                    )

                # Skip if we couldn't determine the related field
                if not related_field_name:
                    continue

                # Prepare filter and update arguments
                filter_kwargs = {related_field_name: source_org}
                update_kwargs = {related_field_name: instance}

                # Handle OneToOne relationships: delete existing relation if it points to the instance
                if isinstance(relation, (models.OneToOneField, models.OneToOneRel)):
                    if existing_relation := related_model.objects.filter(
                        **{related_field_name: instance}
                    ).first():
                        existing_relation.delete()

                # Update the relations in the related model
                related_model.objects.filter(**filter_kwargs).update(**update_kwargs)

            # Delete the organization that needs to be removed
            source_org.delete()

        return instance


class OrganizationKarmaTypeGetPostPatchDeleteSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrgKarmaType
        fields = [
            "title",
            "karma",
            "description",
        ]

    def create(self, validated_data):
        user_id = self.context.get("user_id")
        validated_data["updated_by_id"] = user_id
        validated_data["created_by_id"] = user_id

        return OrgKarmaType.objects.create(**validated_data)


class OrganizationKarmaLogGetPostPatchDeleteSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrgKarmaLog
        fields = [
            "org",
            "karma",
            "type",
        ]

    def create(self, validated_data):
        user_id = self.context.get("user_id")
        validated_data["updated_by_id"] = user_id
        validated_data["created_by_id"] = user_id

        return OrgKarmaLog.objects.create(**validated_data)


class OrganizationImportSerializer(serializers.ModelSerializer):
    created_by_id = serializers.CharField(required=True, allow_null=False)
    updated_by_id = serializers.CharField(required=True, allow_null=False)
    affiliation_id = serializers.CharField(required=False, allow_null=True)
    district_id = serializers.CharField(required=False, allow_null=True)

    class Meta:
        model = Organization
        fields = [
            "id",
            "title",
            "code",
            "org_type",
            "affiliation_id",
            "district_id",
            "created_by_id",
            "updated_by_id",
        ]

    def to_representation(self, instance):
        representation = super().to_representation(instance)

        representation["affiliation_id"] = (
            instance.affiliation.title if instance.affiliation else None
        )
        representation["district_id"] = (
            instance.district.name if instance.district else None
        )

        return representation


class OrganizationVerifySerializer(serializers.ModelSerializer):
    verified = serializers.BooleanField(required=True)
    # Only an approval maps the request onto a real Organization; a rejection
    # has nothing to map to.
    org_id = serializers.PrimaryKeyRelatedField(
        queryset=Organization.objects.all(), required=False, allow_null=True
    )

    def validate(self, attrs):
        if attrs.get("verified") and not attrs.get("org_id"):
            raise serializers.ValidationError(
                {"org_id": "Select the organization to map this request to."}
            )
        return attrs

    def update(self, instance, validated_data):
        if instance.verified:
            raise serializers.ValidationError("Organization already verified")
        verified = validated_data.get("verified")
        org = validated_data.get("org_id")
        # Checked before anything is saved: raising after save() left the
        # request marked verified with no user link created.
        if verified and UserOrganizationLink.objects.filter(
            user_id=instance.created_by_id, org_id=org.id
        ).exists():
            raise serializers.ValidationError(
                "Unable to assign organization to user"
            )
        with transaction.atomic():
            instance.verified = verified
            instance.org = org
            instance.verified_by_id = self.context.get("user_id")
            instance.verified_at = DateTimeUtils.get_current_utc_time()
            instance.save()
            if verified:
                old_link = get_user_college_link(instance.created_by_id)
                UserOrganizationLink.objects.create(
                    user_id=instance.created_by_id,
                    org=org,
                    department_id=instance.department_id,
                    graduation_year=instance.graduation_year,
                    verified=True,
                    created_by_id=instance.verified_by_id,
                )
                drop_campus_lead_if_moved(instance.created_by_id, old_link)
        return instance

    class Meta:
        model = UnverifiedOrganization
        fields = ["verified", "org_id"]


class UnverifiedOrganizationsSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    created_by = serializers.CharField(source="created_by.full_name", read_only=True)
    department = serializers.CharField(source="department.title", read_only=True)
    created_by_muid = serializers.CharField(source="created_by.muid", read_only=True)
    created_by_email = serializers.CharField(source="created_by.email", read_only=True)

    class Meta:
        model = UnverifiedOrganization
        fields = [
            "id",
            "title",
            "org_type",
            "graduation_year",
            "department",
            "created_by",
            "created_by_muid",
            "created_by_email",
            "created_at",
        ]
