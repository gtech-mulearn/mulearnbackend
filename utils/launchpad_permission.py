import jwt
from decouple import config
from rest_framework.permissions import BasePermission
from django.utils import timezone
from datetime import datetime
from db.launchpad import LaunchpadCompanies, LaunchpadRecruiters
from utils.response import CustomResponse
from .exception import UnauthorizedAccessException
from .response import CustomResponse

from django.conf import settings
from rest_framework import authentication
from rest_framework.authentication import get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

from mulearnbackend.settings import SECRET_KEY
from utils.permission import (
    _decoded_payload,
    _payload_cache_get,
    _payload_cache_set,
    check_token_family,
)
from utils.utils import DateTimeUtils

class LaunchpadJWTPermission(BasePermission):
    """
    Custom permission class to authenticate user based on bearer token.

    Attributes:
        token_prefix (str): The prefix of the token in the header.
        secret_key (str): The secret key to verify the token signature.
    """

    token_prefix = "Bearer"
    secret_key = SECRET_KEY

    def authenticate(self, request):
        """
        Authenticates the user based on the bearer token in the header.

        Args:
            request (HttpRequest): The HTTP request object.

        Returns:
            tuple: A tuple of (user, token_payload) if authentication is successful.

        Raises:
            UnauthorizedAccessException: If authentication fails.
        """
        return LaunchpadJWTUtils.is_jwt_authenticated(request)

    def authenticate_header(self, request):
        """
        Returns a string value for the WWW-Authenticate header.

        Args:
            request (HttpRequest): The HTTP request object.

        Returns:
            str: The value for the WWW-Authenticate header.
        """
        return f'{self.token_prefix} realm="api"'


class LaunchpadJWTUtils:
    @staticmethod
    def fetch_user_type(request):
        payload = _decoded_payload(request)
        user_type = payload.get("user_type")
        if user_type is None:
            raise Exception(
                "The corresponding JWT token does not contain the 'user_type' key"
            )
        return user_type

    @staticmethod
    def fetch_user_id(request):
        payload = _decoded_payload(request)
        user_id = payload.get("id")
        if user_id is None:
            raise Exception(
                "The corresponding JWT token does not contain the 'user_id' key"
            )
        return user_id

    @staticmethod
    def is_jwt_authenticated(request):
        token_prefix = "Bearer"
        secret_key = SECRET_KEY
        try:
            raw_header = get_authorization_header(request)
            auth_header = raw_header.decode("utf-8")
            if not auth_header or not auth_header.startswith(token_prefix):
                raise UnauthorizedAccessException("Invalid token header")

            token = auth_header[len(token_prefix):].strip()
            if not token:
                raise UnauthorizedAccessException("Empty Token")

            # Same signing key and algorithm as utils/permission.py, so the
            # per-request decoded-payload cache is shared with it.
            payload = _payload_cache_get(request, raw_header)
            if payload is None:
                payload = jwt.decode(token, secret_key, algorithms=["HS256"], verify=True)
                _payload_cache_set(request, raw_header, payload)

            user_id = payload.get("id")
            expiry = datetime.strptime(payload.get("expiry"), "%Y-%m-%d %H:%M:%S%z")

            if not user_id or expiry < DateTimeUtils.get_current_utc_time():
                raise UnauthorizedAccessException("Token Expired or Invalid")

            check_token_family(payload, "launchpad")

            return None, payload
        except jwt.exceptions.InvalidSignatureError as e:
            raise UnauthorizedAccessException(
                {
                    "hasError": True,
                    "message": {"general": [str(e)]},
                    "statusCode": 1000,
                }
            ) from e
        except jwt.exceptions.DecodeError as e:
            raise UnauthorizedAccessException(
                {
                    "hasError": True,
                    "message": {"general": [str(e)]},
                    "statusCode": 1000,
                }
            ) from e
        except AuthenticationFailed as e:
            raise UnauthorizedAccessException(str(e)) from e
        except Exception as e:
            raise UnauthorizedAccessException(
                {
                    "hasError": True,
                    "message": {"general": [str(e)]},
                    "statusCode": 1000,
                }
            ) from e

    @staticmethod
    def is_logged_in(request):
        try:
            LaunchpadJWTUtils.is_jwt_authenticated(request)
            return True
        except UnauthorizedAccessException:
            return False


class MainOrLaunchpadJWTAuthentication(authentication.BaseAuthentication):
    """For views that serve both main-app users and Launchpad companies or
    recruiters. A token carrying `user_type` is checked as a Launchpad token,
    any other token as a main-app token; each check enforces its own token
    family (security audit C2/H13). The claim is only read here to choose the
    check: the chosen check verifies the signature.
    """

    token_prefix = "Bearer"

    def authenticate(self, request):
        from utils.permission import JWTUtils

        # Any header we can't read (non-UTF-8 bytes, not a JWT) goes to the main
        # check, which refuses it with the normal 403 instead of a 500.
        try:
            auth_header = get_authorization_header(request).decode("utf-8")
            token = auth_header[len(self.token_prefix):].strip() if auth_header.startswith(self.token_prefix) else ""
            claims = jwt.decode(token, options={"verify_signature": False}) if token else {}
        except (UnicodeDecodeError, jwt.exceptions.DecodeError):
            claims = {}
        if isinstance(claims, dict) and "user_type" in claims:
            return LaunchpadJWTUtils.is_jwt_authenticated(request)
        return JWTUtils.is_jwt_authenticated(request)

    def authenticate_header(self, request):
        return f'{self.token_prefix} realm="api"'
