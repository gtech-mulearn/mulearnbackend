"""The legacy token check, as the validator building_blocks' base views use (issue 0026).

settings.API_TOKEN_VALIDATOR names validate_token. It runs utils.permission's check unchanged, so a
new view fails a token exactly as a legacy view does, and passes on only the caller's user id.
"""

from utils.permission import JWTUtils


def validate_token(request) -> str:
    """The caller's user id; raises utils.permission's token failure when the token isn't valid."""
    _, payload = JWTUtils.is_jwt_authenticated(request)
    return payload["id"]
