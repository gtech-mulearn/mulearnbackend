"""System check: settings.API_TOKEN_VALIDATOR names a function (issue 0026).

Without it every token call to a MuLearnAPIView fails with a 500. The check makes a bad path fail in
``manage.py check`` and ``runserver``, and the unit tier runs it against the project's settings
(building_blocks/tests/test_api_views.py). daphne and gunicorn don't run system checks, so the unit tier
is what keeps a bad path out of a deploy. Registered in building_blocks/apps.py.
"""

from django.conf import settings
from django.core.checks import Error

from building_blocks.api.authentication import VALIDATOR_SETTING, load_validator


def check_token_validator(app_configs, **kwargs) -> list[Error]:
    path = getattr(settings, VALIDATOR_SETTING, None)
    problem = None
    if not path or not isinstance(path, str):
        problem = "is not set"
    else:
        try:
            validator = load_validator(path)
        except ImportError as error:
            problem = f"can't be imported: {error}"
        else:
            if not callable(validator):
                problem = f"names {type(validator).__name__}, not a function"
    if problem is None:
        return []
    return [
        Error(
            f"settings.{VALIDATOR_SETTING} {problem}.",
            hint="Set it to the dotted path of a function validate(request) -> user_id.",
            id="building_blocks.E001",
        )
    ]
