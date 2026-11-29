from django.apps import AppConfig


class BuildingBlocksConfig(AppConfig):
    name = "building_blocks"
    verbose_name = "Building blocks"

    def ready(self):
        from building_blocks.observability.slow_queries import connect_celery_signals

        # Celery tasks log their slow queries too; requests get SlowQueryMiddleware (issue 0044).
        connect_celery_signals()
