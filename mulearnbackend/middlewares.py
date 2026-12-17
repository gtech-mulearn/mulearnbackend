from contextlib import suppress
import hashlib
import hmac
import json
import json
import logging
import traceback

import decouple
from django.conf import settings
from django.http import JsonResponse
from rest_framework import status
from rest_framework.renderers import JSONRenderer

from utils.exception import CustomException
from utils.response import CustomResponse
from utils.utils import _CustomHTTPHandler

logger = logging.getLogger("django")


def generate_error_id(exception, request):
    """A stable ID for an error: the same exception on the same route gets the
    same ID, which is how the error-log viewer groups incidents."""
    error_info = f"{type(exception).__name__}: {str(exception)}: {request.method}: {request.path}"
    return hashlib.sha256(error_info.encode()).hexdigest()


def log_request_exception(request, exception):
    """Write an exception to error.log in the format the error-log viewer
    parses, and return its ID. Used by UniversalErrorHandlerMiddleware and by
    the API exception handler (utils.exception), which answers the client with
    the same ID instead of the exception text."""
    body = request._body.decode("utf-8", errors="replace") if hasattr(request, "_body") else "No body"
    auth = request.auth if hasattr(request, "auth") else "No Auth data"

    with suppress(json.JSONDecodeError):
        body = json.loads(body)
        body = json.dumps(body, indent=4)

    with suppress(json.JSONDecodeError, TypeError):
        auth = json.dumps(auth, indent=4)

    exception_id = generate_error_id(exception, request)
    trace = "".join(
        traceback.format_exception(type(exception), exception, exception.__traceback__)
    )

    request_info = (
        f"EXCEPTION INFO:\n"
        f"ID: {exception_id}\n"
        f"TYPE: {type(exception).__name__}\n"
        f"MESSAGE: {str(exception)}\n"
        f"METHOD: {request.method}\n"
        f"PATH: {request.path}\n"
        f"AUTH: \n{auth}\n"
        f"BODY: \n{body}\n"
        f"TRACEBACK: {trace}"
    )
    logger.error(request_info)
    return exception_id


class IpBindingMiddleware(object):
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.META.get("PATH_INFO").split("/")[-1]
        if path == "discord-id":
            client_ip = _CustomHTTPHandler().get_client_ip_address(request)
            arron_ip = decouple.config("AARON_CHETTAN_IP")

            if client_ip != arron_ip:
                return JsonResponse(
                    {
                        "hasError": True,
                        "statusCode": status.HTTP_401_UNAUTHORIZED,
                        "message": "Ip not verified",
                        "response": {},
                    },
                    status=status.HTTP_401_UNAUTHORIZED,
                )

        return self.get_response(request)


class ApiSignatureMiddleware(object):
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        api_path = "/".join(request.META.get("PATH_INFO").split("/")[-3:-1])
        if api_path == "lc/user-validation":
            signature = request.META.get("HTTP_SIGNATURE")
            timestamp = request.META.get("HTTP_TIMESTAMP")
            host = request.META.get("HTTP_HOST")
            request_path = request.META.get("PATH_INFO")
            request_method = request.META.get("REQUEST_METHOD")
            key = f"{request_path}::{request_method}::{timestamp}"
            new_signature = hmac.new(
                key=decouple.config("SECRET_KEY").encode(),
                msg=key.encode(),
                digestmod="SHA256",
            ).hexdigest()
            if new_signature != signature:
                return JsonResponse(
                    {
                        "hasError": True,
                        "statusCode": status.HTTP_401_UNAUTHORIZED,
                        "message": "Signature not verified",
                        "response": {},
                    },
                    status=status.HTTP_401_UNAUTHORIZED,
                )
        return self.get_response(request)


class UniversalErrorHandlerMiddleware:
    """
    Middleware for handling exceptions and generating error responses.

    Args:
        get_response: The callable that takes a request and returns a response.

    Methods:
        __call__(self, request): Process the request and return the response.
        log_exception(self, request, exception): Log the exception and request information.
        process_exception(self, request, exception): Process the exception and return a response.

    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Cache the body so log_exception can still print it after a view has
        # consumed the stream. Multipart uploads are skipped: reading them here
        # holds the whole file in memory a second time (Django's upload handlers
        # already buffer or spool it), and a file is of no use in an error log.
        if not request.META.get("CONTENT_TYPE", "").startswith("multipart/"):
            _ = request.body
        return self.get_response(request)

    def log_exception(self, request, exception):
        """Log the exception and request information to error.log."""
        return log_request_exception(request, exception)

    def generate_error_id(self, exception, request):
        return generate_error_id(exception, request)

    def process_exception(self, request, exception):
        """
        Process the exception and return a response.

        Args:
            request: The request object.
            exception: The exception object.

        Returns:
            A response object.

        """
        self.log_exception(request, exception)
        raise exception
