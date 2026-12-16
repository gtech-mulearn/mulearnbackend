import logging
from datetime import datetime

import requests
from django.db.models import F, Prefetch
from rest_framework.views import APIView
from db.hackathon import Hackathon

from db.integrations import Integration, IntegrationAuthorization
from db.task import InterestGroup, KarmaActivityLog, TaskList, UserIgLink
from db.user import User
from utils.exception import CustomException
from utils.response import CustomResponse
from utils.utils import external_json_request
from utils.types import IntegrationType
from utils.utils import DateTimeUtils, send_template_mail

from .. import integrations_helper
from . import kkem_helper
from .kkem_serializer import KKEMAuthorization, KKEMUserSerializer
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from rest_framework import serializers as s
from utils.public_endpoint import public_endpoint


@public_endpoint(reason="KKEM partner API: @token_required checks the partner key")
class KKEMBulkKarmaAPI(APIView):
    @integrations_helper.token_required(IntegrationType.KKEM.value)
    @extend_schema(
        tags=['Integrations - Kkem'],
        description="Retrieve K K E M Bulk Karma.",
        responses={200: KKEMUserSerializer},
    )
    def get(self, request):
        base_queryset = (
            User.objects.filter(
                integration_authorization_user__integration__name=IntegrationType.KKEM.value,
                integration_authorization_user__verified=True,
            )
            .distinct()
            .annotate(jsid=F("integration_authorization_user__integration_value"))
            .select_related("wallet_user")
            .prefetch_related(
                Prefetch(
                    "user_ig_link_user",
                    queryset=UserIgLink.objects.select_related("ig"),
                ),
                # (Every approved karma log, with its task and IG, used to be
                # prefetched here; the per-IG sums now come from one grouped
                # query, KKEMUserSerializer.ig_karma_by_user.)
            )
            .distinct()
        )

        if from_datetime_str := request.GET.get("from_datetime"):
            try:
                from_datetime = datetime.strptime(
                    from_datetime_str, "%Y-%m-%dT%H:%M:%S"
                )
                base_queryset = base_queryset.filter(
                    karma_activity_log_user__updated_at__gte=from_datetime
                )
            except CustomException:
                return CustomResponse(
                    general_message="Invalid datetime format",
                ).get_failure_response()

        users = list(base_queryset)
        serialized_users = KKEMUserSerializer(
            users, many=True,
            context={"ig_karma": KKEMUserSerializer.ig_karma_by_user([user.id for user in users])},
        )

        return CustomResponse(response=serialized_users.data).get_success_response()


@public_endpoint(reason="KKEM partner API: @token_required checks the partner key")
class KKEMIndividualKarmaAPI(APIView):
    @integrations_helper.token_required(IntegrationType.KKEM.value)
    @extend_schema(
        tags=['Integrations - Kkem'],
        description="Retrieve K K E M Individual Karma.",
        responses={200: KKEMUserSerializer},
    )
    def get(self, request, muid):
        kkem_user = (
            User.objects.filter(
                integration_authorization_user__integration__name=IntegrationType.KKEM.value,
                integration_authorization_user__verified=True,
                muid=muid,
            )
            .annotate(jsid=F("integration_authorization_user__integration_value"))
            .first()
        )

        if not kkem_user:
            return CustomResponse(
                general_message="User not found"
            ).get_failure_response()

        serializer = KKEMUserSerializer(kkem_user)
        return CustomResponse(response=serializer.data).get_success_response()


@public_endpoint(
    reason="KKEM account linking: request and email confirmation",
    review="M5: KKEM integration hardening",
)
class KKEMAuthorizationAPI(APIView):
    @extend_schema(tags=['Integrations - Kkem'], description="Create K K E M Authorization.",
        responses={200: OpenApiResponse(description="Authorization created; confirmation email sent.")},
    )
    def post(self, request):
        request.data["verified"] = False
        kkem_auth_serializer = KKEMAuthorization(
            data=request.data, context={"type": "register"}
        )

        try:
            if not kkem_auth_serializer.is_valid():
                return CustomResponse(
                    general_message=kkem_auth_serializer.errors
                ).get_failure_response()

            kkem_auth_serializer.save()
            kkem_link = kkem_auth_serializer.data

            kkem_link["token"] = integrations_helper.generate_confirmation_token(
                str(kkem_link["link_id"])
            )

            send_template_mail(
                context=kkem_link,
                subject="KKEM integration request!",
                address=["KKEM", "verify_integration.html"],
            )

            return CustomResponse(
                general_message="We've set up your authorization! Please check your email for further instructions."
            ).get_success_response()

        except CustomException as e:
            return CustomResponse(general_message=str(e)).get_failure_response()

    @extend_schema(tags=['Integrations - Kkem'], description="Partially update K K E M Authorization.",
        responses={200: inline_serializer(
            name='KkemAuthorizationPatchResponse',
            fields={
                'accessToken': s.CharField(),
                'refreshToken': s.CharField(),
            },
        )},
    )
    def patch(self, request, token):
        try:
            link_id = integrations_helper.get_authorization_id(token)
            authorization = IntegrationAuthorization.objects.get(id=link_id)

            authorization.verified = True
            authorization.updated_at = DateTimeUtils.get_current_utc_time()
            kkem_helper.send_data_to_kkem(authorization)

            user_id = authorization.user.id
            response = integrations_helper.get_access_token(token=user_id)

            authorization.save()
            return CustomResponse(
                general_message="Successfully connected your KKEM & μLearn accounts!",
                response=response,
            ).get_success_response()

        except IntegrationAuthorization.DoesNotExist:
            return CustomResponse(
                general_message="Invalid or missing Token"
            ).get_failure_response()

        except CustomException as e:
            return CustomResponse(general_message=str(e)).get_failure_response()


@public_endpoint(
    reason="KKEM account linking: log in with the muLearn password",
    review="H4: no throttle yet (P1.5)",
)
class KKEMIntegrationLogin(APIView):
    @extend_schema(tags=['Integrations - Kkem'], description="Create K K E M Integration Login.",
        responses={200: inline_serializer(
            name='KkemIntegrationLoginResponse',
            fields={
                'accessToken': s.CharField(),
                'refreshToken': s.CharField(),
                'data': inline_serializer(
                    name='KkemIntegrationLoginDataResponse',
                    fields={
                        'email': s.CharField(),
                        'full_name': s.CharField(),
                        'muid': s.CharField(),
                        'link_id': s.CharField(),
                        'verified': s.BooleanField(),
                    },
                    allow_null=True, required=False,
                ),
            },
        )},
    )
    def post(self, request):
        try:
            email_or_muid = request.data.get("emailOrMuid")
            password = request.data.get("password")

            response = integrations_helper.get_access_token(
                email_or_muid=email_or_muid, password=password
            )

            general_message = "You have been logged in successfully"

            if request.data.get("param", None):
                general_message = "Successfully connected your KKEM & μLearn accounts!"

                request.data["verified"] = True
                serialized_set = KKEMAuthorization(
                    data=request.data, context={"type": "login"}
                )

                if not serialized_set.is_valid():
                    return CustomResponse(
                        general_message=serialized_set.errors
                    ).get_failure_response()

                serialized_set.save()
                response["data"] = serialized_set.data

            return CustomResponse(
                general_message=general_message, response=response
            ).get_success_response()

        except CustomException as e:
            return CustomResponse(general_message=str(e)).get_failure_response()


@public_endpoint(
    reason="KKEM: jobseeker details for KKEM's encrypted link",
    review="M5: AES-ECB link data, calls KKEM with muLearn's key",
)
class KKEMdetailsFetchAPI(APIView):
    @extend_schema(tags=['Integrations - Kkem'], description="Retrieve K K E Mdetails Fetch.",
        responses={200: OpenApiResponse(description="KKEM jobseeker details returned from the KKEM API.")},
    )
    def get(self, request, encrypted_data):
        try:
            details = kkem_helper.decrypt_kkem_data(encrypted_data)
            jsid = details["jsid"][0]

            integration = Integration.objects.get(name=IntegrationType.KKEM.value)
            token, BASE_URL = integration.token, integration.base_url

            response, failure = external_json_request(
                "post",
                f"{BASE_URL}/MuLearn/api/jobseeker-details",
                "KKEM",
                data=f'{{"job_seeker_id": {jsid}}}',
                headers={"Authorization": f"Bearer {token}"},
            )
            if failure:
                return failure
            response_data = response.json()

            if "response" in response_data:
                response_data = response_data["response"]

            if not response_data["request_status"]:
                error_message = response_data.get("msg", "Unknown Error")
                return CustomResponse(
                    general_message=error_message
                ).get_failure_response()

            else:
                result_data = response_data["data"]

            return CustomResponse(response=result_data).get_success_response()

        except CustomException as e:
            return CustomResponse(general_message=str(e)).get_failure_response()


@public_endpoint(
    reason="KKEM: muid for KKEM's encrypted link",
    review="M5: AES-ECB link data without a MAC",
)
class KKEMUserStatusAPI(APIView):
    @extend_schema(tags=['Integrations - Kkem'], description="Retrieve K K E M User Status.",
        responses={200: KKEMUserSerializer},
    )
    def get(self, request, encrypted_data):
        try:
            details = kkem_helper.decrypt_kkem_data(encrypted_data)
            return CustomResponse(
                response={"muid": details["mu_id"][0] if "mu_id" in details else None}
            ).get_success_response()

        except CustomException as e:
            return CustomResponse(general_message=str(e)).get_failure_response()


@public_endpoint(reason="KKEM partner API: @token_required checks the partner key")
class HackathonStatsAPI(APIView):
    @integrations_helper.token_required(IntegrationType.KKEM.value)
    @extend_schema(tags=['Integrations - Kkem'], description="Retrieve Hackathon Stats.",
        responses={200: inline_serializer(
            name='KkemHackathonStatResponse',
            fields={
                'hackathon': s.CharField(),
                'registered_people': s.IntegerField(),
                'shortlisted_people': s.IntegerField(),
                'selection_criteria': s.CharField(),
                'total_participants': s.IntegerField(),
                'winning_team_members': s.IntegerField(),
            },
            many=True,
        )},
    )
    def get(self, request):
        return CustomResponse(
            response=[
                {
                    "hackathon" : "GTA CodeStorm",
                    "registered_people": 451,
                    "shortlisted_people": 202,
                    "selection_criteria": "GitHub, Portfolio",
                    "total_participants": 168,
                    "winning_team_members": 30,
                },
                {
                    "hackathon" : "GTA Sandshore",
                    "registered_people": 1765,
                    "shortlisted_people": 150,
                    "selection_criteria": "Phase 1 scrutiny by task submission",
                    "total_participants": 110,
                    "winning_team_members": 29,
                },
                {
                    "hackathon" : "Beyond Us",
                    "registered_people": 374,
                    "shortlisted_people": 203,
                    "selection_criteria": "Mainly focused on final years or 2023 Graduates. Also checked GitHub Profile and Behance",
                    "total_participants": 143,
                    "winning_team_members": 19,
                },
            ]
        ).get_success_response()
