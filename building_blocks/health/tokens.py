"""The token /healthz/deps requires (ADR-040): dependency status is for operators, not the public."""

import hmac

from django.conf import settings

HEADER = "X-Health-Token"


def deps_token_ok(request) -> bool | None:
    """None while HEALTH_DEPS_TOKEN is unset or blank; otherwise whether the request's X-Health-Token matches it.

    Compared in constant time. A missing header compares as empty, which never matches a token.
    """
    token = (settings.HEALTH_DEPS_TOKEN or "").strip()
    if not token:
        return None
    return hmac.compare_digest(request.headers.get(HEADER, "").encode(), token.encode())
