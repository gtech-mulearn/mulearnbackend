"""A refused campus score write, and the response it becomes."""
from utils.response import CustomResponse


class SubmissionError(Exception):
    """Raised by the services; views turn it into a failure response."""

    def __init__(self, message, status_code=400, errors=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.errors = errors or {}


def failure(message, code=400, errors=None):
    return CustomResponse(general_message=message, message=errors or {}).get_failure_response(
        status_code=code, http_status_code=code,
    )


def error_response(error):
    return failure(error.message, error.status_code, error.errors)


def not_found(what="Submission"):
    return failure(f"{what} not found.", 404)
