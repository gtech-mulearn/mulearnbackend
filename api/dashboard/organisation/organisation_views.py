import uuid
from io import BytesIO
from tempfile import NamedTemporaryFile

from django.db import transaction
from django.db.models import F, ProtectedError
from django.http import FileResponse
from openpyxl import load_workbook
from rest_framework.views import APIView
from db.organization import (
    Department,
    OrgAffiliation,
    Organization,
    UnverifiedOrganization,
    UserOrganizationLink,
    District,
)
from db.user import User

from api.dashboard.campus.campus_score import guards as campus_score_guards
from api.dashboard.campus.campus_score.org_move import move_campus_score_data
from utils.permission import (
    CustomizePermission,
    JWTUtils,
    capability_required,
    role_required,
)
from utils.response import CustomResponse
from utils.types import (
    ManagementType,
    OrganizationType,
    RoleType,
    WebHookActions,
    WebHookCategory,
)
from utils.utils import CommonUtils, DiscordWebhooks, ImportCSV
from .serializers import (
    AffiliationCreateUpdateSerializer,
    AffiliationSerializer,
    DepartmentSerializer,
    InstitutionCreateUpdateSerializer,
    InstitutionSerializer,
    InstitutionPrefillSerializer,
    OrganizationMergerSerializer,
    OrganizationKarmaTypeGetPostPatchDeleteSerializer,
    OrganizationKarmaLogGetPostPatchDeleteSerializer,
    OrganizationImportSerializer,
    OrganizationVerifySerializer,
    UnverifiedOrganizationsSerializer,
)
from drf_spectacular.utils import extend_schema, OpenApiResponse
from utils.public_endpoint import public_endpoint


class InstitutionPostUpdateDeleteAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Institution Post Update Delete.",
        request=InstitutionCreateUpdateSerializer,
        responses={200: InstitutionCreateUpdateSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        serializer = InstitutionCreateUpdateSerializer(
            data=request.data, context={"user_id": user_id}
        )

        if serializer.is_valid():
            serializer.save()

            if request.data.get("org_type") == OrganizationType.COMMUNITY.value:
                DiscordWebhooks.general_updates(
                    WebHookCategory.COMMUNITY.value,
                    WebHookActions.CREATE.value,
                    request.data.get("title"),
                )

            return CustomResponse(
                general_message="Organisation added successfully"
            ).get_success_response()

        return CustomResponse(general_message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Update Institution Post Update Delete.",
        responses={200: InstitutionCreateUpdateSerializer},
    )
    def put(self, request, org_code):
        user_id = JWTUtils.fetch_user_id(request)

        organization = Organization.objects.filter(code=org_code).first()

        if organization is None:
            return CustomResponse(
                general_message="Invalid organization code"
            ).get_failure_response()

        old_title = organization.title
        old_type = organization.org_type

        serializer = InstitutionCreateUpdateSerializer(
            organization, data=request.data, context={"user_id": user_id}
        )

        if serializer.is_valid():
            serializer.save()

            if (
                request.data.get("title") != old_title
                and old_type == OrganizationType.COMMUNITY.value
            ):
                DiscordWebhooks.general_updates(
                    WebHookCategory.COMMUNITY.value,
                    WebHookActions.EDIT.value,
                    request.data.get("title"),
                    old_title,
                )

            if (
                request.data.get("org_type") != OrganizationType.COMMUNITY.value
                and old_type == OrganizationType.COMMUNITY.value
            ):
                DiscordWebhooks.general_updates(
                    WebHookCategory.COMMUNITY.value,
                    WebHookActions.DELETE.value,
                    old_title,
                )

            if (
                old_type != OrganizationType.COMMUNITY.value
                and request.data.get("org_type") == OrganizationType.COMMUNITY.value
            ):
                title = request.data.get("title") or old_title
                DiscordWebhooks.general_updates(
                    WebHookCategory.COMMUNITY.value, WebHookActions.CREATE.value, title
                )

            return CustomResponse(
                general_message="Organization edited successfully"
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Organisation'], description="Delete Institution Post Update Delete.",
        responses={200: InstitutionCreateUpdateSerializer},
    )
    def delete(self, request, org_code):
        if not (organisation := Organization.objects.filter(code=org_code).first()):
            return CustomResponse(
                general_message=f"Org with code '{org_code}', does not exist"
            ).get_failure_response()

        if refused := campus_score_guards.delete_or_conflict(
            organisation, "This organization is still used by other records, such as campus submissions, so it can't be deleted."
        ):
            return refused
        org_type = organisation.org_type

        if org_type == OrganizationType.COMMUNITY.value:
            DiscordWebhooks.general_updates(
                WebHookCategory.COMMUNITY.value,
                WebHookActions.DELETE.value,
                organisation.title,
            )

        return CustomResponse(
            general_message="Organization deleted successfully"
        ).get_success_response()




@public_endpoint(reason="Public institution list")
class InstitutionAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Institution.",
        responses={200: InstitutionSerializer},
    )
    def get(self, request, org_type, district_id=None):
        if district_id:
            organisations = Organization.objects.filter(
                org_type=org_type, district_id=district_id
            )
        else:
            organisations = Organization.objects.filter(org_type=org_type)

        params = request.query_params
        zone_id = params.get("zone_id")
        state_id = params.get("state_id")
        country_id = params.get("country_id")
        affiliation_id = params.get("affiliation_id")

        if zone_id:
            organisations = organisations.filter(district__zone_id=zone_id)
        if state_id:
            organisations = organisations.filter(district__zone__state_id=state_id)
        if country_id:
            organisations = organisations.filter(
                district__zone__state__country_id=country_id
            )
        if affiliation_id:
            organisations = organisations.filter(affiliation_id=affiliation_id)

        # cached_total_karma / cached_member_count are denormalised onto
        # `organization` and refreshed by mu_celery.org_aggregates_cron. They must
        # NOT be annotated here: the campus search page sorts by them, so ordering
        # applies
        # across the whole result set before LIMIT, which meant a correlated
        # subquery ran for every organisation on every request - and Django's
        # Paginator ran the entire annotated query a second time for `count`.
        # Any annotation carrying an aggregate or subquery forces that count
        # into a `SELECT COUNT(*) FROM (...)` wrapper, so keeping the queryset
        # annotation-free is what makes the count a plain indexed COUNT(*).
        org_queryset = (
            organisations
            .select_related("affiliation", "district__zone__state__country")
            # Highest karma first. Many organisations tie (often on 0), so pk
            # keeps the order stable; without it pages can repeat or skip rows.
            .order_by("-cached_total_karma", "-pk")
        )

        paginated_queryset = CommonUtils.get_paginated_queryset(
            org_queryset,
            request,
            [
                "title",
                "code",
                "affiliation__title",
                "district__name",
                "district__zone__name",
                "district__zone__state__name",
                "district__zone__state__country__name",
            ],
            {
                "title": "title",
                "code": "code",
                "affiliation": "affiliation__title",
                "district": "district__name",
                "zone": "district__zone__name",
                "state": "district__zone__state__name",
                "country": "district__zone__state__country__name",
                "karma": "cached_total_karma",
                "user_count": "cached_member_count",
            },
        )

        serializer = InstitutionSerializer(
            paginated_queryset.get("queryset"), many=True
        )

        return CustomResponse(
            response={
                "data": serializer.data,
                "pagination": paginated_queryset.get("pagination"),
            }
        ).get_success_response()


class InstitutionCSVAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Institution C S V.",
        responses={200: InstitutionSerializer},
    )
    def get(self, request, org_type):
        organizations = (
            Organization.objects.filter(org_type=org_type)
            .select_related(
                "affiliation",
                "district__zone__state__country",
                "district__zone__state",
                "district__zone",
                "district",
            )
        )
        # No prefetch of user_organization_link_org: it existed only to feed the
        # old InstitutionSerializer.get_user_count, which now reads the
        # denormalised cached_member_count column. On a full export this was
        # loading every verified link and user for every organisation.

        serializer = InstitutionSerializer(organizations, many=True).data

        return CommonUtils.generate_csv(serializer, f"{org_type} data")


class InstitutionDetailsAPI(APIView):
    @role_required(
        [
            RoleType.ADMIN.value,
        ]
    )
    @extend_schema(tags=['Dashboard - Organisation'], description="Retrieve Institution Details.",
        responses={200: InstitutionSerializer},
    )
    def get(self, request, org_code):
        # karma/user_count read straight off the denormalised columns maintained by
        # mu_celery.org_aggregates_cron (verified members only) - matches what
        # InstitutionAPI shows on the org list page for the same organisation,
        # instead of a separately-computed, unfiltered-by-verified live Sum that
        # could show a different total here than on the list page.
        organization = Organization.objects.filter(code=org_code).values(
            "id",
            "title",
            "code",
            affiliation_uuid=F("affiliation__id"),
            affiliation_name=F("affiliation__title"),
            district_uuid=F("district__id"),
            district_name=F("district__name"),
            zone_uuid=F("district__zone__id"),
            zone_name=F("district__zone__name"),
            state_uuid=F("district__zone__state__id"),
            state_name=F("district__zone__state__name"),
            country_uuid=F("district__zone__state__country__id"),
            country_name=F("district__zone__state__country__name"),
            karma=F("cached_total_karma"),
            user_count=F("cached_member_count"),
        )

        return CustomResponse(response=organization).get_success_response()


class GetInstitutionsAPI(APIView):
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Get Institutions.",
        responses={200: InstitutionSerializer},
    )
    def get(self, request, org_type, district_id=None):
        if district_id:
            organisations = Organization.objects.filter(
                org_type=org_type, district_id=district_id
            )
        else:
            organisations = Organization.objects.filter(org_type=org_type)

        # InstitutionSerializer reads affiliation and district > zone > state >
        # country for every row; without this that is about five queries per
        # organisation on an unauthenticated list (same chain as InstitutionAPI).
        organisations = organisations.select_related(
            "affiliation", "district__zone__state__country"
        )

        paginated_organisations = CommonUtils.get_paginated_queryset(
            organisations, request, ["title", "code"]
        )

        organisation_serializer = InstitutionSerializer(
            paginated_organisations.get("queryset"), many=True
        )
        return CustomResponse().paginated_response(
            data=organisation_serializer.data,
            pagination=paginated_organisations.get("pagination"),
        )


class AffiliationGetPostUpdateDeleteAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Affiliation Get Post Update Delete.",
        responses={200: AffiliationSerializer},
    )
    def get(self, request):
        affiliation = OrgAffiliation.objects.all()
        paginated_queryset = CommonUtils.get_paginated_queryset(
            affiliation, request, ["id", "title"]
        )
        serializer = AffiliationSerializer(
            paginated_queryset.get("queryset"), many=True
        )
        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Affiliation Get Post Update Delete.",
        request=AffiliationCreateUpdateSerializer,
        responses={200: AffiliationSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        serializer = AffiliationCreateUpdateSerializer(
            data=request.data,
            context={
                "user_id": user_id,
            },
        )

        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                general_message=f"{request.data.get('title')} added successfully"
            ).get_success_response()

        return CustomResponse(general_message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Update Affiliation Get Post Update Delete.",
        responses={200: AffiliationCreateUpdateSerializer},
    )
    def put(self, request, affiliation_id):
        user_id = JWTUtils.fetch_user_id(request)

        affiliation = OrgAffiliation.objects.filter(id=affiliation_id).first()

        if affiliation is None:
            return CustomResponse(
                general_message="Invalid affiliation"
            ).get_failure_response()

        serializer = AffiliationCreateUpdateSerializer(
            affiliation, data=request.data, context={"user_id": user_id}
        )

        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                general_message=f"{affiliation.title} Edited Successfully"
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Organisation'], description="Delete Affiliation Get Post Update Delete.",
        responses={200: AffiliationSerializer},
    )
    def delete(self, request, affiliation_id):
        affiliation = OrgAffiliation.objects.filter(id=affiliation_id).first()

        if affiliation is None:
            return CustomResponse(
                general_message="Invalid affiliation id"
            ).get_failure_response()

        if refused := campus_score_guards.delete_or_conflict(
            affiliation, "This affiliation is still used by other records, such as campus submissions, so it can't be deleted."
        ):
            return refused

        return CustomResponse(
            general_message=f"{affiliation.title} Deleted Successfully"
        ).get_success_response()


class DepartmentAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Department.",
        responses={200: DepartmentSerializer},
    )
    def get(self, request, dept_id=None):
        if dept_id:
            departments = Department.objects.filter(id=dept_id)
        else:
            departments = Department.objects.all()

        paginated_queryset = CommonUtils.get_paginated_queryset(
            departments, request, ["title"], {"title": "title"}
        )

        serializer = DepartmentSerializer(paginated_queryset.get("queryset"), many=True)

        return CustomResponse().paginated_response(
            data=serializer.data, pagination=paginated_queryset.get("pagination")
        )

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Department.",
        request=DepartmentSerializer,
        responses={200: DepartmentSerializer},
    )
    def post(self, request):
        serializer = DepartmentSerializer(
            data=request.data, context={"request": request}
        )

        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                general_message=f"{request.data.get('title')} created successfully"
            ).get_success_response()

        return CustomResponse(response=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Update Department.",
        responses={200: DepartmentSerializer},
    )
    def put(self, request, department_id):
        department = Department.objects.get(id=department_id)

        serializer = DepartmentSerializer(
            department, data=request.data, context={"request": request}
        )

        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                general_message=f"{department.title} updated successfully"
            ).get_success_response()

        return CustomResponse(response=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Organisation'], description="Delete Department.",
        responses={200: DepartmentSerializer},
    )
    def delete(self, request, department_id):
        department = Department.objects.get(id=department_id)

        department.delete()
        return CustomResponse(
            general_message=f"{department.title} deleted successfully"
        ).get_success_response()


class AffiliationListAPI(APIView):
    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Organisation'], description="Retrieve Affiliation List.",
        responses={200: AffiliationSerializer},
    )
    def get(self, request):
        affiliation = OrgAffiliation.objects.all().values("id", "title")

        return CustomResponse(response=affiliation).get_success_response()


class InstitutionPrefillAPI(APIView):
    @role_required(
        [
            RoleType.ADMIN.value,
        ]
    )
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Institution Prefill.",
        responses={200: InstitutionPrefillSerializer},
    )
    def get(self, request, org_code):
        organization = (
            Organization.objects.filter(code=org_code)
            .select_related("affiliation", "district__zone__state__country")
            .first()
        )

        serializer = InstitutionPrefillSerializer(organization, many=False).data

        return CustomResponse(response=serializer).get_success_response()


class OrganizationMergerView(APIView):
    permission_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Organisation'], description="Retrieve Organization Merger.",
        responses={200: OrganizationMergerSerializer},
    )
    def get(self, request, organisation_id):
        try:
            destination = Organization.objects.get(pk=organisation_id)
            serializer = OrganizationMergerSerializer(destination, data=request.data)
            if not serializer.is_valid():
                return CustomResponse(
                    general_message=serializer.errors
                ).get_failure_response()

            return CustomResponse(response=serializer.data).get_success_response()

        except Organization.DoesNotExist:
            return CustomResponse(
                general_message="An organization with the given id doesn't exist"
            ).get_failure_response()

    @role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Organisation'], description="Partially update Organization Merger.",
        responses={200: OrganizationMergerSerializer},
    )
    def patch(self, request, organisation_id):
        try:
            destination = Organization.objects.get(pk=organisation_id)
            serializer = OrganizationMergerSerializer(destination, data=request.data)
            if not serializer.is_valid():
                return CustomResponse(
                    general_message=serializer.errors
                ).get_failure_response()
            serializer.save()

            return CustomResponse(
                general_message=f"Organizations merged successfully into {destination.title}."
            ).get_success_response()

        except Organization.DoesNotExist:
            return CustomResponse(
                general_message="An organization with the given id doesn't exist"
            ).get_failure_response()


class OrganizationKarmaTypeGetPostPatchDeleteAPI(APIView):
    permission_classes = [CustomizePermission]

    # Security audit (H11): verified Admins or the Manage Organization capability.
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Organization Karma Type Get Post Patch Delete.",
        request=OrganizationKarmaTypeGetPostPatchDeleteSerializer,
        responses={200: OrganizationKarmaTypeGetPostPatchDeleteSerializer},
    )
    @capability_required(ManagementType.MANAGE_ORGANIZATION.value)
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        serializer = OrganizationKarmaTypeGetPostPatchDeleteSerializer(
            data=request.data, context={"user_id": user_id}
        )
        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                "Organization karma type created successfully"
            ).get_success_response()

        return CustomResponse(serializer.errors).get_failure_response()


class OrganizationKarmaLogGetPostPatchDeleteAPI(APIView):
    permission_classes = [CustomizePermission]

    # Security audit (H11): verified Admins or the Manage Organization capability.
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Organization Karma Log Get Post Patch Delete.",
        request=OrganizationKarmaLogGetPostPatchDeleteSerializer,
        responses={200: OrganizationKarmaLogGetPostPatchDeleteSerializer},
    )
    @capability_required(ManagementType.MANAGE_ORGANIZATION.value)
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        serializer = OrganizationKarmaLogGetPostPatchDeleteSerializer(
            data=request.data, context={"user_id": user_id}
        )

        if serializer.is_valid():
            serializer.save()

            return CustomResponse(
                "Organization karma Log created successfully"
            ).get_success_response()

        return CustomResponse(serializer.errors).get_failure_response()


class OrganisationBaseTemplateAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Organisation'], description="Retrieve Organisation Base Template.",
        responses={200: OpenApiResponse(description="XLSX file download")},
    )
    def get(self, request):
        wb = load_workbook("./excel-templates/organisation_base_template.xlsx")
        ws = wb["Data Definitions"]
        affiliations = OrgAffiliation.objects.all().values_list("title", flat=True)
        districts = District.objects.all().values_list("name", flat=True)
        org_types = OrganizationType.get_all_values()

        data = {
            "org_type": org_types,
            "affiliation": affiliations,
            "district": districts,
        }
        # Write data column-wise
        for col_num, (col_name, col_values) in enumerate(data.items(), start=1):
            for row, value in enumerate(col_values, start=2):
                ws.cell(row=row, column=col_num, value=value)
        # Save the file
        with NamedTemporaryFile() as tmp:
            tmp.close()  # with statement opened tmp, close it so wb.save can open it
            wb.save(tmp.name)
            with open(tmp.name, "rb") as f:
                f.seek(0)
                new_file_object = f.read()
        return FileResponse(
            BytesIO(new_file_object),
            as_attachment=True,
            filename="organisation_base_template.xlsx",
        )


class OrganisationImportAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Organisation Import.",
        request=OrganizationImportSerializer,
        responses={200: OrganizationImportSerializer},
    )
    def post(self, request):
        try:
            file_obj = request.FILES["organisation_list"]
        except KeyError:
            return CustomResponse(
                general_message="File not found."
            ).get_failure_response()

        excel_data = ImportCSV()
        excel_data = excel_data.read_excel_file(file_obj)

        if not excel_data:
            return CustomResponse(
                general_message="Empty csv file."
            ).get_failure_response()

        temp_headers = ["title", "code", "org_type", "affiliation", "district"]
        first_entry = excel_data[0]
        for key in temp_headers:
            if key not in first_entry:
                return CustomResponse(
                    general_message=f"{key} does not exist in the file."
                ).get_failure_response()

        excel_data = [row for row in excel_data if any(row.values())]
        valid_rows = []
        error_rows = []

        title_excel = set()
        code_excel = set()
        title_db = set(Organization.objects.values_list("title", flat=True))
        code_db = set(Organization.objects.values_list("code", flat=True))

        affiliations_to_fetch = set()
        districts_to_fetch = set()

        for row in excel_data[1:]:
            title = row.get("title")
            if not title:
                row["error"] = "Missing title."
                error_rows.append(row)
                excel_data.remove(row)
                continue
            elif title in title_excel:
                row["error"] = f"Duplicate title in excel: {title}"
                error_rows.append(row)
                excel_data.remove(row)
                continue
            elif title in title_db:
                row["error"] = f"Duplicate title in database: {title}"
                error_rows.append(row)
                excel_data.remove(row)
                continue
            else:
                title_excel.add(title)

            code = row.get("code")
            if not code:
                row["error"] = "Missing code."
                error_rows.append(row)
                excel_data.remove(row)
                continue
            elif code in code_excel:
                row["error"] = f"Duplicate code in excel: {code}"
                error_rows.append(row)
                excel_data.remove(row)
                continue
            elif code in code_db:
                row["error"] = f"Duplicate code in database: {code}"
                error_rows.append(row)
                excel_data.remove(row)
                continue
            else:
                code_excel.add(code)

            affiliation = row.get("affiliation")
            district = row.get("district")

            affiliations_to_fetch.add(affiliation)
            districts_to_fetch.add(district)

        affiliations = OrgAffiliation.objects.filter(
            title__in=affiliations_to_fetch
        ).values("id", "title")

        districts = District.objects.filter(name__in=districts_to_fetch).values(
            "id", "name"
        )

        affiliations_dict = {
            affiliation["title"]: affiliation["id"] for affiliation in affiliations
        }
        districts_dict = {district["name"]: district["id"] for district in districts}
        org_types = OrganizationType.get_all_values()

        for row in excel_data[1:]:
            affiliation = row.pop("affiliation")
            district = row.pop("district")

            affiliation_id = (
                affiliations_dict.get(affiliation) if affiliation is not None else None
            )
            district_id = districts_dict.get(district)
            org_type = row.get("org_type")

            if affiliation and not affiliation_id:
                row["error"] = f"Invalid affiliation: {affiliation}"
                error_rows.append(row)
            elif not district_id:
                row["error"] = f"Invalid district: {district}"
                error_rows.append(row)
            elif org_type not in org_types:
                row["error"] = f"Invalid org_type: {org_type}"
                error_rows.append(row)
            else:
                user_id = JWTUtils.fetch_user_id(request)
                row["id"] = str(uuid.uuid4())
                row["updated_by_id"] = user_id
                row["created_by_id"] = user_id
                row["affiliation_id"] = affiliation_id
                row["district_id"] = district_id
                valid_rows.append(row)

        organization_list_serializer = OrganizationImportSerializer(
            data=valid_rows, many=True
        )
        success_data = []
        if organization_list_serializer.is_valid():
            organization_list_serializer.save()
            for organization_data in organization_list_serializer.data:
                success_data.append(
                    {
                        "title": organization_data.get("title", ""),
                        "code": organization_data.get("code", ""),
                        "org_type": organization_data.get("org_type", ""),
                        "affiliation": organization_data.get("affiliation_id", ""),
                        "district": organization_data.get("district_id", ""),
                    }
                )
        else:
            error_rows.append(organization_list_serializer.errors)

        return CustomResponse(
            response={"Success": success_data, "Failed": error_rows}
        ).get_success_response()


class TransferAPI(APIView):
    permission_classes = [CustomizePermission]

    # Security audit (C3): this moves every member of one org into another and
    # deletes the first org, so only verified Admins or users with the Manage
    # Organization capability may call it. It had no authentication before.
    @extend_schema(tags=['Dashboard - Organisation'], description="Create Transfer.",
        responses={200: OpenApiResponse(description="Organisation transfer success message")},
    )
    @capability_required(ManagementType.MANAGE_ORGANIZATION.value)
    def post(self, request):
        from_code = request.data.get("from_id")
        to_code = request.data.get("to_id")
        if not (from_org := Organization.objects.filter(code=from_code).first()):
            return CustomResponse(
                response={"From Organisations not present"}
            ).get_failure_response()
        if not (to_org := Organization.objects.filter(code=to_code).first()):
            return CustomResponse(
                response={"To Organisations not present"}
            ).get_failure_response()

        if from_org.pk == to_org.pk:
            return CustomResponse(
                general_message="You can't transfer an organization to itself."
            ).get_failure_response()

        try:
            with transaction.atomic():
                UserOrganizationLink.objects.filter(org=from_org).update(org=to_org)
                move_campus_score_data(from_org, to_org)
                from_org.delete()
        except ProtectedError:
            return campus_score_guards.conflict(
                "The old organization is still used by other records, so nothing was transferred."
            )
        return CustomResponse(
            response={"Organisations transferred successfully"}
        ).get_success_response()


class UnverifiedOrganizationsListAPI(APIView):
    permission_classes = [CustomizePermission]

    # extend_schema must be outermost: role_required doesn't functools.wraps,
    # so the schema drf-spectacular reads would be hidden on the inner fn.
    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Retrieve Unverified Organizations List.",
        responses={200: UnverifiedOrganizationsSerializer},
    )
    @role_required([RoleType.ADMIN.value])
    def get(self, request):
        unverified_orgs = (
            UnverifiedOrganization.objects.select_related("created_by", "department")
            .filter(verified__isnull=True)
            .order_by("-created_at")
        )
        # The College tab filters by type; the frontend only sends
        # OrganizationType values.
        org_type = request.query_params.get("org_type")
        if org_type:
            unverified_orgs = unverified_orgs.filter(org_type=org_type)

        paginated_queryset = CommonUtils.get_paginated_queryset(
            unverified_orgs,
            request,
            ["title", "created_by__full_name", "department__title"],
            {
                "title": "title",
                "created_by": "created_by__full_name",
                "department": "department__title",
                "created_at": "created_at",
            },
        )
        seializer = UnverifiedOrganizationsSerializer(
            paginated_queryset.get("queryset"), many=True
        )
        return CustomResponse().paginated_response(
            data=seializer.data, pagination=paginated_queryset.get("pagination")
        )


class VerifyOrganizationAPI(APIView):
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Organisation'],
        description="Create Verify Organization.",
        request=OrganizationVerifySerializer,
        responses={200: OrganizationVerifySerializer},
    )
    @role_required([RoleType.ADMIN.value])
    def post(self, request, uorg_id):
        user_id = JWTUtils.fetch_user_id(request)
        unverifed_org = UnverifiedOrganization.objects.filter(id=uorg_id).first()
        if not unverifed_org:
            return CustomResponse(
                general_message="Organization does not exist"
            ).get_failure_response()
        serialzier = OrganizationVerifySerializer(
            data=request.data, context={"user_id": user_id}
        )
        if serialzier.is_valid():
            serialzier.update(unverifed_org, serialzier.validated_data)
            return CustomResponse(
                general_message="Organization verified successfully"
            ).get_success_response()
        return CustomResponse(general_message=serialzier.errors).get_failure_response()
