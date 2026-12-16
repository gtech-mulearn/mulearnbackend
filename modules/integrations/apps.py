from django.apps import AppConfig


class IntegrationsConfig(AppConfig):
    name = "modules.integrations"
    label = "integrations"
    verbose_name = "Integrations"

    def ready(self):
        # Registers this module's policies. ready() never touches the database.
        from modules.integrations import policies  # noqa: F401
