from django.apps import AppConfig


class BuildingBlocksConfig(AppConfig):
    name = "building_blocks"
    verbose_name = "Building blocks"

    def ready(self):
        from django.core import checks

        from building_blocks import flags
        from building_blocks.api import schema  # noqa: F401  registers the service-client auth scheme
        from building_blocks.api.checks import check_token_validator
        from building_blocks.observability.slow_queries import connect_celery_signals

        # A bad settings.API_TOKEN_VALIDATOR fails at startup, not on the first request (issue 0026).
        checks.register(check_token_validator)

        # Celery tasks log their slow queries too; requests get SlowQueryMiddleware (issue 0044).
        connect_celery_signals()

        # Every module's flags.py declares its flags before the first request or task (issue 0074).
        flags.discover()
