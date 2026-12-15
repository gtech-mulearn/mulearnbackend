import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.serializers import ValidationError
from rest_framework.views import exception_handler as drf_exception_handler, set_rollback


class CustomException(Exception):
    def __init__(self, detail="Something went wrong", status_code=403):
        self.detail = detail
        self.status_code = status_code


class UnauthorizedAccessException(ValidationError):
    def __init__(self, detail="Something went wrong", status_code=403):
        self.detail = detail
        self.status_code = status_code


# ----------------------------------------------------------- error responses
#
# Security audit P1.4 (R7). Every error an API view raises leaves in the one
# CustomResponse envelope {hasError, statusCode, message, response} with the
# right HTTP status, and never with internal text: an unexpected exception
# answers 500 with a generic message and an error_id that matches the entry in
# error.log (the admin error-log viewer shows it under the same ID).

GENERIC_ERROR_MESSAGE = "Something went wrong. Please try again."

logger = logging.getLogger(__name__)


def hidden_error(where: str, public_message: str = GENERIC_ERROR_MESSAGE) -> str:
    """Call inside an `except` block instead of sending str(e): logs the
    current exception with its traceback and returns the text to send."""
    logger.error("hidden_error where=%s", where, exc_info=True)
    return public_message


def _as_text_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _message_from(data) -> dict:
    """DRF error data ({"detail": ...}, field errors, a list or a string) as
    the envelope's message: {"general": [...], <field>: [...]}."""
    general = []
    fields = {}
    if isinstance(data, dict):
        for key, value in data.items():
            if key in ("detail", "non_field_errors"):
                general.extend(_as_text_list(value))
            else:
                fields[key] = value
    else:
        general.extend(_as_text_list(data))
    return {"general": general} | fields


def _envelope(status_code: int, message: dict, response=None) -> dict:
    return {
        "hasError": True,
        "statusCode": status_code,
        "message": message,
        "response": {} if response is None else response,
    }


def _is_envelope(data) -> bool:
    return isinstance(data, dict) and "hasError" in data and "message" in data


def _log_unexpected(exc, request) -> str:
    """Write the exception to error.log in the format the error-log viewer
    reads, and return its ID."""
    # Imported here: the middleware module imports this one.
    from mulearnbackend.middlewares import log_request_exception

    django_request = getattr(request, "_request", request)
    return log_request_exception(django_request, exc)


def api_exception_handler(exc, context):
    """REST_FRAMEWORK["EXCEPTION_HANDLER"]."""
    request = context.get("request")

    if isinstance(exc, CustomException):
        # The project's own "tell the user" error, raised past a view that did
        # not catch it. Views that catch it answer 400 with its text, so the
        # uncaught case answers the same instead of a 500.
        set_rollback()
        return Response(
            _envelope(status.HTTP_400_BAD_REQUEST, {"general": _as_text_list(exc.detail)}),
            status=status.HTTP_400_BAD_REQUEST,
        )

    response = drf_exception_handler(exc, context)

    if response is None:
        # Not a DRF exception: a bug or an outage. Never send its text.
        set_rollback()
        try:
            error_id = _log_unexpected(exc, request)
        except Exception:  # logging must never turn a 500 into a crash
            logger.exception("api_exception_handler: could not write the error log")
            error_id = None
        return Response(
            _envelope(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                {"general": [GENERIC_ERROR_MESSAGE]},
                {"error_id": error_id} if error_id else None,
            ),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if _is_envelope(response.data):
        # Already shaped (token decode failures carry statusCode 1000, which
        # the dashboard reads as "refresh the token"). Keep it as it is.
        return response

    response.data = _envelope(response.status_code, _message_from(response.data))
    return response

