"""Every setting mulearnbackend/settings.py reads, with its type (issue 0020, ADR-048).

A setting that was required before this declaration existed is required in every environment,
so startup behaves as it did. Narrow ``required_in`` to the environments that need a value,
for example ``frozenset({"staging", "production"})``, once that's been agreed. Check an env file
before a deploy with ``python manage.py config_check --env-file <path>``.
"""

from building_blocks.config import ALL_ENVIRONMENTS as ALL
from building_blocks.config import URL, Choices, RedisURL, Setting, declare
from building_blocks.tasks import DEFAULT_VISIBILITY_TIMEOUT, MIN_VISIBILITY_TIMEOUT
from mulearnbackend import celery_schedules

declare(
    Setting("MULEARN_ENV", str, default="local"),
    # Core
    Setting("SECRET_KEY", str, required_in=ALL, secret=True),
    Setting("DEBUG", bool, default=False),
    Setting("ALLOWED_HOSTS", list[str], required_in=ALL),
    Setting("SYSTEM_ADMIN_ID", str, required_in=ALL),
    Setting("DRAIN_FLAG_PATH", str, default="/tmp/mulearn-drain"),
    # The X-Health-Token /healthz/deps requires. Unset or blank, /healthz/deps answers 404.
    Setting("HEALTH_DEPS_TOKEN", str, default=None, secret=True),
    # What `manage.py schema_check` does when the database hasn't applied an alter in
    # schema/REQUIRED (issue 0052): warn logs it, enforce refuses to start. Stays warn until the
    # db-scripts runner records applied alters on production (issue 0051).
    Setting("SCHEMA_CHECK", Choices({"warn", "enforce"}), default="warn"),
    Setting("ENABLE_SWAGGER", bool, default=False),
    # The per-request deadline (issue 0033, building_blocks/request_deadline.py): 9 s, 29 s on long
    # admin paths, for GET and HEAD requests that haven't changed anything. Turned on with the
    # gunicorn and nginx cut-over (issues 0045, 0047).
    Setting("REQUEST_DEADLINES", bool, default=False),
    # How many proxies in front of the app append to X-Forwarded-For (DRF's NUM_PROXIES): 1 behind
    # nginx alone, 2 behind the load balancer and nginx. Unset, DRF counts callers by the whole
    # header, which a caller can write themselves; 0 ignores the header.
    Setting("NUM_PROXIES", int, default=None, minimum=0),
    # @command raises on a cross-module transaction when on, and logs and counts when off.
    # Unset means DEBUG (building_blocks/persistence/command.py).
    Setting("COMMAND_GUARD_STRICT", bool, default=None),
    # Redis
    Setting("REDIS_HOST", str, required_in=ALL),
    Setting("REDIS_PORT", int, required_in=ALL),
    # The evictable cache and the non-evicting state store (issue 0071, ADR-043). Unset or empty, they
    # use REDIS_HOST/REDIS_PORT databases 1 and 2 as before. Secret: a URL can carry a password.
    Setting("REDIS_CACHE_URL", RedisURL, default="", secret=True),
    Setting("REDIS_STATE_URL", RedisURL, default="", secret=True),
    # Database. USER, PASSWORD, HOST and PORT are empty on the SQLite test tier.
    Setting("DATABASE_ENGINE", str, required_in=ALL),
    Setting("DATABASE_NAME", str, required_in=ALL),
    Setting("DATABASE_USER", str, required_in=ALL),
    Setting("DATABASE_PASSWORD", str, required_in=ALL, secret=True),
    Setting("DATABASE_HOST", str, required_in=ALL),
    Setting("DATABASE_PORT", str, required_in=ALL),
    # Seconds a thread keeps its database connection between requests (issue 0046, ADR-019); 0 closes
    # it after every request. Raise it to 60 only once gunicorn gthread has served one clean week in
    # that environment (deploy/README.md). An ASGI server refuses to start with anything but 0
    # (building_blocks/db_connections.py).
    Setting("CONN_MAX_AGE", int, default=0, minimum=0),
    # Logging
    Setting("LOGGER_DIR_PATH", str, required_in=ALL),
    Setting("LOG_LEVEL", str, default="WARNING"),
    Setting("LOG_FORMAT", Choices({"text", "json"}), default="text"),
    # files: request.log, error.log and root.log under LOGGER_DIR_PATH. stdout: every line to standard
    # output, for the container runtime to collect; the image sets it (issue 0035).
    Setting("LOG_OUTPUT", Choices({"files", "stdout"}), default="files"),
    # Statements slower than this many milliseconds are logged at WARNING; 0 logs every statement.
    Setting("SLOW_QUERY_MS", int, default=200, minimum=0),
    # Telemetry (issue 0043, building_blocks/observability/otel.py and sentry.py). Both stay off until
    # set. OTEL_EXPORTER_OTLP_ENDPOINT is the collector's OTLP/HTTP base URL (http://localhost:4318
    # when empty). RELEASE names the running build, such as the image tag, in Sentry.
    Setting("OTEL_ENABLED", bool, default=False),
    Setting("OTEL_EXPORTER_OTLP_ENDPOINT", URL, default=""),
    Setting("SENTRY_DSN", URL, default="", secret=True),
    Setting("RELEASE", str, default=""),
    # Email
    Setting("EMAIL_BACKEND", str, required_in=ALL),
    Setting("EMAIL_HOST", str, required_in=ALL),
    Setting("EMAIL_HOST_USER", str, required_in=ALL),
    Setting("EMAIL_HOST_PASSWORD", str, required_in=ALL, secret=True),
    Setting("EMAIL_PORT", int, required_in=ALL),
    Setting("EMAIL_USE_TLS", bool, required_in=ALL),
    Setting("FROM_MAIL", str, required_in=ALL),
    Setting("FR_DOMAIN_NAME", str, required_in=ALL),
    # Integrations. An empty URL means the integration isn't configured.
    Setting("WADHWANI_CLIENT_AUTH_URL", URL, required_in=ALL),
    Setting("WADHWANI_CLIENT_SECRET", str, required_in=ALL, secret=True),
    Setting("WADHWANI_BASE_URL", URL, required_in=ALL),
    Setting("RAZORPAY_ID", str, required_in=ALL),
    Setting("RAZORPAY_SECRET", str, required_in=ALL, secret=True),
    Setting("QSEVERSE_BASE_URL", URL, required_in=ALL),
    Setting("QSEVERSE_API_KEY", str, required_in=ALL, secret=True),
    Setting("BACKEND_API_KEY", str, required_in=ALL, secret=True),
    # Images: the backend signs upload grants; the media worker stores and serves them (utils/media_grants.py).
    Setting("MEDIA_GRANT_PRIVATE_KEY", str, required_in=ALL, secret=True),
    Setting("MEDIA_GRANT_KEY_ID", str, required_in=ALL),
    Setting("MEDIA_WORKER_URL", URL, required_in=ALL),
    Setting("MEDIA_PUBLIC_BASE_URL", URL, required_in=ALL),
    Setting("MEDIA_SERVICE_SECRET", str, required_in=ALL, secret=True),
    Setting("MEDIA_CLEANUP_DRY_RUN", bool, default=True),
    # Notifications and push
    Setting("NOTIFICATION_DISPATCH_MODE", str, default="inline"),
    Setting("NOTIFICATION_BROADCAST_THRESHOLD", int, default=500),
    Setting("NOTIFICATION_UNREAD_COUNT_CACHE_TTL", int, default=60),
    Setting("FIREBASE_CREDENTIALS", str, default="", secret=True),
    Setting("PUSH_ENABLED", bool, default=True),
    # Celery beat: all, none or schedule names from SCHEDULES in mulearnbackend/celery_schedules.py.
    Setting("BEAT_SCHEDULES", str, default="all", check=celery_schedules.validate),
    # Celery broker. Seconds before Redis delivers an unacknowledged message again; it must exceed the
    # longest task time limit (building_blocks/tasks.py).
    Setting("CELERY_VISIBILITY_TIMEOUT", int, default=DEFAULT_VISIBILITY_TIMEOUT, minimum=MIN_VISIBILITY_TIMEOUT),
)
