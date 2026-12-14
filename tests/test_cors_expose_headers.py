"""Browsers let cross-origin JavaScript read X-Request-Id and Retry-After (CORS_EXPOSE_HEADERS).

Without Access-Control-Expose-Headers, a browser hides every response header outside the CORS
safelist from the dashboard and the app, so they couldn't show a request id or honour Retry-After.
"""

from django.conf import settings
from django.test import Client

ORIGIN = "https://app.example.org"


def exposed(response) -> set[str]:
    return {name.strip().lower() for name in response.headers.get("Access-Control-Expose-Headers", "").split(",")}


def test_a_cross_origin_response_exposes_the_request_id_and_retry_after():
    response = Client().get("/healthz/live", HTTP_ORIGIN=ORIGIN)

    assert response.status_code == 200
    assert response.headers["X-Request-Id"]
    assert {"x-request-id", "retry-after"} <= exposed(response)


def test_the_settings_expose_both_headers():
    assert {"X-Request-Id", "Retry-After"} <= set(settings.CORS_EXPOSE_HEADERS)
