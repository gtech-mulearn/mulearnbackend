
import requests

from utils.utils import EXTERNAL_REQUEST_TIMEOUT
from django.conf import settings
from rest_framework.views import APIView
from utils.response import CustomResponse
from utils.exception import hidden_error
from .serializers import IssueVCSerializer
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from rest_framework import serializers as s
from utils.public_endpoint import public_endpoint


BASE_URL = settings.QSEVERSE_BASE_URL
API_KEY = settings.QSEVERSE_API_KEY
HEADERS = {
    "Content-Type": "application/json",
    "Authorization": f"ApiKey {API_KEY}"
}


@public_endpoint(
    reason="QSverse integration",
    review="H8: partner proxy using muLearn's key with no login (P0.11, parked)",
)
class IssueVerifiableCredentialView(APIView):
    @extend_schema(
        tags=['Integrations - Qseverse'],
        description="Create Issue Verifiable Credential.",
        request=IssueVCSerializer,
        responses={200: IssueVCSerializer},
    )
    def post(self, request):
        serializer = IssueVCSerializer(data=request.data)
        if serializer.is_valid():
            payload = {
                "api_key": API_KEY,
                **serializer.validated_data,
                "send_email": True,
            }
            try:
                response = requests.post(
                    f"{BASE_URL}api/issue_vc_app",
                    json=payload,
                    headers=HEADERS,
                timeout=EXTERNAL_REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                return CustomResponse(
                    response=response.json()
                ).get_success_response()
            except requests.exceptions.RequestException as e:
                return CustomResponse(
                    response={"error": hidden_error("qseverse_proxy", "Partner service error. Please try again.")}
                ).get_failure_response()
        return CustomResponse(
            response=serializer.errors
        ).get_failure_response()


@public_endpoint(
    reason="QSverse integration",
    review="H8: partner proxy using muLearn's key with no login (P0.11, parked)",
)
class GetAllConnectedUsersView(APIView):
    @extend_schema(tags=['Integrations - Qseverse'], description="Retrieve Get All Connected Users.",
        responses={200: inline_serializer(
            name='QseverseConnectedUserItem',
            fields={
                'did': s.CharField(),
                'name': s.CharField(required=False, allow_null=True),
                'email': s.EmailField(required=False, allow_null=True),
            },
            many=True,
        )},
    )
    def get(self, request):
        try:
            response = requests.get(
                f"{BASE_URL}api/app/connected-users",
                headers=HEADERS,
                timeout=EXTERNAL_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            return CustomResponse(
                response=response.json()
            ).get_success_response()
        except requests.exceptions.RequestException as e:
            return CustomResponse(
                response={"error": hidden_error("qseverse_proxy", "Partner service error. Please try again.")}
            ).get_failure_response()


@public_endpoint(
    reason="QSverse integration",
    review="H8: partner proxy using muLearn's key with no login (P0.11, parked)",
)
class GetConnectedUserView(APIView):
    @extend_schema(tags=['Integrations - Qseverse'], description="Retrieve Get Connected User.",
        responses={200: inline_serializer(
            name='QseverseConnectedUserDidsResponse',
            fields={
                'dids': s.ListField(child=s.CharField()),
            },
        )},
    )
    def get(self, request):
        key = request.query_params.get("key")
        value = request.query_params.get("value")

        if not key or not value:
            return CustomResponse(
                response={"error": "Missing 'key' or 'value'"}
            ).get_failure_response()

        try:
            response = requests.get(
                f"{BASE_URL}api/app/connected-users/search",
                headers=HEADERS,
                timeout=EXTERNAL_REQUEST_TIMEOUT,
                params={"key": key, "value": value},
            )
            response.raise_for_status()
            data = response.json()
            matching_users = data.get("matching_users", [])
            dids = [user.get("did") for user in matching_users if user.get("did")]

            return CustomResponse(
                response={"dids": dids}
            ).get_success_response()
        except requests.exceptions.RequestException as e:
            return CustomResponse(
                response={"error": hidden_error("qseverse_proxy", "Partner service error. Please try again.")}
            ).get_failure_response()


@public_endpoint(
    reason="QSverse integration",
    review="H8: partner proxy using muLearn's key with no login (P0.11, parked)",
)
class GetQSCredentialsView(APIView):
    @extend_schema(tags=['Integrations - Qseverse'], description="Retrieve Get Q S Credentials.",
        responses={200: inline_serializer(
            name='QseverseCredentialItem',
            fields={
                'credentialId': s.CharField(),
                'templateId': s.CharField(),
                'issuedTo': s.CharField(required=False, allow_null=True),
                'issuedAt': s.CharField(required=False, allow_null=True),
                'status': s.CharField(required=False, allow_null=True),
            },
            many=True,
        )},
    )
    def get(self, request):
        try:
            response = requests.get(
                f"{BASE_URL}api/user/credentials",
                headers=HEADERS,
                timeout=EXTERNAL_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            return CustomResponse(
                response=response.json()
            ).get_success_response()
        except requests.exceptions.RequestException as e:
            return CustomResponse(
                response={"error": hidden_error("qseverse_proxy", "Partner service error. Please try again.")}
            ).get_failure_response()
