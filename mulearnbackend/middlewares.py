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

from building_blocks.observability.logging import REQUEST_DUMP_LOGGER, redact
from utils.exception import CustomException
from utils.response import CustomResponse
from utils.utils import _CustomHTTPHandler

# A child of "django", so its lines still reach error.log, which the Error Log page reads.
logger = logging.getLogger(REQUEST_DUMP_LOGGER)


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
        """
        Log the exception and prints the information in CLI.

        Args:
            request: The request object.
            exception: The exception object.

        """

        body = request._body.decode("utf-8", errors="replace") if hasattr(request, "_body") else "No body"
        auth = request.auth if hasattr(request, "auth") else "No Auth data"

        # Redact by key before formatting: a password the log scan would have to find in the
        # formatted text is safer never put there.
        with suppress(json.JSONDecodeError):
            body = json.loads(body)
            body = json.dumps(redact(body), indent=4)

        with suppress(json.JSONDecodeError):
            auth = json.dumps(redact(auth), indent=4)

        exception_id = self.generate_error_id(exception, request)

        request_info = (
            f"EXCEPTION INFO:\n"
            f"ID: {exception_id}\n"
            f"TYPE: {type(exception).__name__}\n"
            f"MESSAGE: {str(exception)}\n"
            f"METHOD: {request.method}\n"
            f"PATH: {request.path}\n"
            f"AUTH: \n{auth}\n"
            f"BODY: \n{body}\n"
            f"TRACEBACK: {traceback.format_exc()}"
        )
        logger.error(request_info)

    def generate_error_id(self, exception, request):
        error_info = f"{type(exception).__name__}: {str(exception)}: {request.method}: {request.path}"

        hash_object = hashlib.sha256(error_info.encode())
        return hash_object.hexdigest()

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
