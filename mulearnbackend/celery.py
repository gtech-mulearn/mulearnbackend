import os
import pkgutil

from celery import Celery
from celery.signals import beat_init, worker_init, worker_process_init, worker_process_shutdown
from kombu import Queue

import mu_celery
from mulearnbackend.celery_routing import LEGACY_QUEUE, QUEUES, TASK_ROUTES

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mulearnbackend.settings")

# Every module in mu_celery, so every task (and every beat entry's task) is registered in the
# worker. A hand-written list left 7 of the 14 beat entries pointing at tasks no worker had
# (issue 0064); autodiscover_tasks() below only finds tasks.py in installed apps. Test modules
# (test_*.py, tests/) are left out, so workers never import test code.
TASK_MODULES = sorted(
    f"mu_celery.{module.name}"
    for module in pkgutil.iter_modules(mu_celery.__path__)
    if not module.name.startswith("test")
)
# Task modules in building_blocks other than building_blocks/tasks.py, which autodiscovery finds.
BUILDING_BLOCK_TASK_MODULES = ("building_blocks.messaging.dispatch", "building_blocks.messaging.retention")

app = Celery("mulearnbackend", include=[*TASK_MODULES, *BUILDING_BLOCK_TASK_MODULES])

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Named queues and routes (mulearnbackend/celery_routing.py). A worker started without -Q
# consumes every queue declared here.
app.conf.task_queues = [Queue(name) for name in (*QUEUES, LEGACY_QUEUE)]
app.conf.task_default_queue = "default"
app.conf.task_routes = TASK_ROUTES

# Load task modules from all registered Django apps.
app.autodiscover_tasks()


@worker_init.connect
def check_state_redis(**kwargs):
    """Warn once per worker if the state Redis, which holds the broker, can evict (issue 0071)."""
    from building_blocks import cache as redis_roles

    redis_roles.warn_if_state_evicts()


# Telemetry (issue 0043), each off until configured. Never at import: every Django process imports
# this module (mulearnbackend/__init__.py), the web's too. Sentry starts in the worker's main process
# and restarts its sender in each child it forks. OpenTelemetry starts in each pool process, as its
# Celery instrumentation asks: worker_process_init is sent by the prefork pool (the default) and the
# solo pool, so a worker started with -P threads sends no traces.
@worker_init.connect
def start_error_reports(**kwargs):
    from building_blocks.observability import sentry

    sentry.setup()


@worker_process_init.connect
def start_worker_telemetry(**kwargs):
    from building_blocks.observability import otel

    otel.setup("worker")


# A pool process leaves through os._exit, which runs no exit handlers: send the error from its last
# task first. The Celery instrumentation flushes OpenTelemetry here itself, after this, within a second.
@worker_process_shutdown.connect
def flush_worker_errors(**kwargs):
    import sentry_sdk

    sentry_sdk.flush(timeout=2)


@beat_init.connect
def start_beat_telemetry(**kwargs):
    from building_blocks.observability import otel, sentry

    otel.setup("beat")
    sentry.setup()
