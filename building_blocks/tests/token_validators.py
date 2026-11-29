"""Test-only token validators for API_TOKEN_VALIDATOR (issue 0026)."""


def no_user_id(request):
    """A misbehaving validator: it accepts the token but names no user."""
    return ""


NOT_CALLABLE = "a string, not a function"
