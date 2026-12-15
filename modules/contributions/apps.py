from django.apps import AppConfig


class ContributionsConfig(AppConfig):
    name = "modules.contributions"
    label = "contributions"
    verbose_name = "Contributions"

    def ready(self):
        # Registers this module's policies. ready() never touches the database.
        from modules.contributions import policies  # noqa: F401
