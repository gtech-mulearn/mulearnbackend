"""X-Dry-Run on internal calls (issue 0091).

A service client sends ``X-Dry-Run: true`` to learn what a call would do without doing it: the
Discord bot's shadow mode (issue 0103). MuLearnAPIView.dispatch runs such a call to an
InternalAPIView inside persistence.dry_run(), so whatever it writes is rolled back, its outbox
events included, and answers with the response the call would have had, plus ``X-Dry-Run: true``.

- Any value but ``false`` (in any case) is a dry run, so a mistyped header never writes. A value
  that is neither ``true`` nor ``false`` is then refused, 400 ``platform.invalid_dry_run``, once
  the client has signed in.
- Token callers' views ignore the header: only internal views take dry runs.
- What isn't in the database isn't rolled back: the call still counts against the client's quota,
  and its log lines are written.
"""

from building_blocks.errors import ValidationFailed, error_code

DRY_RUN_HEADER = "X-Dry-Run"
_VALUES = {"true": True, "false": False}


@error_code("platform.invalid_dry_run", "Invalid X-Dry-Run")
class InvalidDryRun(ValidationFailed):
    public_message = f'{DRY_RUN_HEADER} must be "true" or "false".'


def _value(request) -> str:
    return request.headers.get(DRY_RUN_HEADER, "false").strip().lower()


def is_dry_run(request) -> bool:
    """Whether the call runs as a dry run: any value but "false" (module docstring)."""
    return _value(request) != "false"


def check_dry_run(request) -> None:
    """Refuse a value that is neither "true" nor "false" (InvalidDryRun)."""
    if _value(request) not in _VALUES:
        raise InvalidDryRun()
