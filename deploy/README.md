# Deploying the backend

How the image runs, and the steps a maintainer takes on each host. Nothing here changes a host on
its own: every step is a change to that host's compose file or `.env`.

## The image (issue 0035)

The `Dockerfile` builds in two stages. The first compiles the dependencies from
`requirements.lock`, every package hash-checked, into `/opt/venv`. The second copies that venv
onto a clean `python:3.10-slim-bookworm` with only the MySQL client library, so the image carries
no compiler. Built locally, the image is 381 MB, down from 769 MB.

The image:

- runs as the user `app`, uid and gid 10001, which owns only `/var/log/mulearnbackend`,
  `/app/assets` and `/app/media`;
- logs to standard output (`LOG_OUTPUT=stdout`), where the container runtime collects it, and
  writes no log files;
- runs `gunicorn -c gunicorn.conf.py mulearnbackend.wsgi` unless the service gives another command;
- reports its health every 30 s (`deploy/healthcheck.py`, below).

CI's `image` job builds it and runs `scripts/check_image.sh`. That script checks the image runs as
uid 10001, imports its dependencies, holds no env file, docs, load tests, `tests/` (but the one
file the app reads from it at run time) or `building_blocks/tests/`. A few old test files inside
`api/` and the pytest config are still copied: `.dockerignore` leaves out folders, not every test. Then it checks that gunicorn serves
`/healthz/live`, Docker reports it healthy, and no log file was written. To run it with podman,
build with `podman build --format docker`: podman's default OCI format drops `HEALTHCHECK`.
`image` isn't a required check yet: `.github/rulesets/` lists the required ones.

### What changes on a host today

Every service built from the image in `docker-compose.yml`, `docker-compose.pod.yml` and
`docker-compose.local.yml` sets `user: root` and `LOG_OUTPUT: files`. They run as before, as root
and writing log files into the mounted log directory. The web services keep their own entrypoint
(`schema_check`, then `runserver`), so the image's gunicorn command isn't used there until the
gunicorn cut-over (issues 0045 and 0047).

One thing is new: the web services now report a health status, from the image's `HEALTHCHECK`.
It asks runserver for `/healthz/live` every 30 s, which answers 200 and writes no log line, and
`docker ps` shows the result. The Celery services turn the health check off: they serve no HTTP.

### Moving a host to the unprivileged user

Do this per host, after the image has run there for a while as root.

1. Give uid 10001 the directories the services write to: the web service's log directory
   (`./logs`), the Celery services' (`/var/log/mulearnbackend` on the host), and the assets and
   media. On the main host:

   ```sh
   sudo chown -R 10001:10001 ./logs /var/log/mulearnbackend \
       /var/www/mulearnbackend/assets /var/www/mulearnbackend/media
   ```

   On pod 1 the paths are `./logs`, `/var/log/mulearn-pod1`, `/var/www/mulearn-pod1/assets` and
   `/var/www/mulearn-pod1/media`. A log directory the app user can't write stops Celery at start
   (`Unable to configure handler 'error_log'`) while `LOG_OUTPUT` is `files`.
2. The web services mount the checkout over `/app` (`.:/app`). The app user only reads it, so
   files must be world-readable and directories world-searchable (644 and 755 are enough). It
   writes only to `assets/` and `media/`, which are mounted on their own. (`/api/v1/public/gta-sandshore/`
   used to keep its last answer in `response.json` in the checkout; it keeps it in the cache now.)
3. In the compose file, remove `user: root` from each service. Keep `LOG_OUTPUT: files` while
   whatever reads the host's log files still needs them; remove it to log to `docker logs` only.
   The dashboard's Error Log page is one of them: `/api/v1/dashboard/error-log/` reads, downloads
   and clears the files under `LOGGER_DIR_PATH`, and answers "Not Found" without them. Keep
   `files` on the web services until that page reads logs from somewhere else.
4. `sudo docker-compose up --build -d`, then check:

   ```sh
   sudo docker exec mulearnbackend id -u                                   # 10001
   sudo docker inspect --format '{{.State.Health.Status}}' mulearnbackend  # healthy
   ```

To go back, put `user: root` back and run `sudo docker-compose up -d`.

### Installing requirements on pod 1

`pod1-roll.yml`'s "Install backend requirements" runs `pip install -r requirements.txt` inside the
running container. With this image that can't work. The runtime stage has no compiler, so a
package built from source, such as `mysqlclient`, can't be installed there. The app user can't
write to `/opt/venv` either. The step also names the service `backend`, which
`docker-compose.pod.yml` calls `mulearnbackend`, so it already fails today. Use "Restart all
services" instead: it runs `up --build -d`, which rebuilds the image from `requirements.lock`.
That workflow deploys a live pod, so this change leaves it alone.

### The health check

`HEALTHCHECK` runs `python /app/deploy/healthcheck.py` every 30 s and gives it 5 s. The script
asks `http://127.0.0.1:${HEALTHCHECK_PORT:-8000}/healthz/live` and is healthy on a 200 only; a
redirect, any other status or no answer is unhealthy. It sends the `Host` header from
`HEALTHCHECK_HOST`, or else the first `ALLOWED_HOSTS` entry ("*" becomes `localhost`, a leading
"." is dropped), so Django accepts the request. Set `HEALTHCHECK_HOST` if that entry isn't one the
app answers on.

Docker only reports the status: `restart: always` doesn't restart an unhealthy container.

## Persistent database connections (issue 0046)

`CONN_MAX_AGE` in `.env` is how many seconds, counted from when it was opened, a thread's database
connection may be reused. Django checks it at the start and end of each request, so a connection
older than that is closed when its thread's next request starts or ends; an idle thread keeps its
connection until then, or until MySQL's `wait_timeout` drops it. It defaults to 0, which closes the
connection at the end of every request, as before.
`CONN_HEALTH_CHECKS` is on, so a kept connection is pinged before a request first uses it, and
reopened if MySQL dropped it.

Under ASGI, `CONN_MAX_AGE` above 0 stops the app: `mulearnbackend/asgi.py` raises before it
serves anything (`building_blocks/db_connections.py`). That includes `manage.py runserver` with
daphne installed, which is how the compose files serve the web today; there the error is logged
and the autoreloader keeps the container running, but nothing answers. Under ASGI every request
runs on a thread of its own, so a kept connection would leak with each request.

Raise it only when all three hold for that environment:

1. The web service runs gunicorn (`gunicorn -c gunicorn.conf.py mulearnbackend.wsgi`) and has run
   it for one clean week. That means no `WORKER TIMEOUT` in gunicorn's log, no 502 from nginx for
   the app, and a steady `Threads_connected` in MySQL.
2. The connections fit. Each of these can hold one connection at a time:
   - every gunicorn thread: `WEB_WORKERS` × 4 per node;
   - every Celery worker process (its `--concurrency`, by default the number of CPUs);
   - beat, and the outbox relay on each node;
   - any management command running at the time.

   Each of those processes (every gunicorn worker, not every thread) also keeps the connection
   its start-up check opens (`db/apps.py`) until MySQL's `wait_timeout` closes it, whatever
   `CONN_MAX_AGE` says. Count one more per process.

   Their sum must stay under 80% of MySQL's `max_connections`
   (`SHOW VARIABLES LIKE 'max_connections'`).
3. MySQL's `wait_timeout` is longer than `CONN_MAX_AGE`, so MySQL seldom drops a connection the
   app still counts as open. It can still drop one an idle thread kept; the health check reopens
   it, at the cost of a ping.

Then set `CONN_MAX_AGE=60` in that environment's `.env` and restart the services. After the
change, `SHOW GLOBAL STATUS LIKE 'Connections'` should grow much more slowly than requests do,
and `Threads_connected` should settle near the sum from step 2. To go back, set
`CONN_MAX_AGE=0` and restart.

## Traces, metrics and error reports (issue 0043)

Each is off until its setting is in the environment's `.env`, and changes nothing until then. To
turn them on, after the collector or the Sentry project exists:

1. Tracing and metrics: set `OTEL_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT` to the
   collector's OTLP/HTTP base URL (`http://collector:4318`, without `/v1/traces`). Restart the web,
   the workers and beat. A span shows the route a request matched, never its path.
2. Error reports: set `SENTRY_DSN` to the project's DSN, and `RELEASE` to the image tag being
   deployed, then restart them. A test: a request that fails appears in Sentry within a minute,
   with the request's method and no path, user, headers or body. Set `SENTRY_AGENT_HINTS=0` too:
   sentry-sdk 3 otherwise prints a hint for coding agents to standard error each time it starts.

Every worker must run the prefork pool (the default) or the solo pool to send traces: `-P threads`
sends errors but no traces. Spans and metrics are sent in the background, never on a request's
path. While the collector is down each process logs export errors, and a stopping process waits
for its last export at most 5 seconds (a gunicorn worker, beat, the relay) or 1 second (a Celery
pool process), plus up to 2 seconds for Sentry, then exits and drops what it hadn't sent. A
gunicorn worker does that after its last request, and `graceful_timeout` (35 s) bounds the two
together, so a request still running near the end leaves the export less time. A collector that
can't be reached shows in the logs, never as Sentry events. Telemetry starts in each gunicorn
worker because `preload_app` is off. If it is turned on, telemetry would start once, in the master,
and each worker would depend on the SDK to restart its export threads after the fork: start it in a
`post_fork` hook instead, as OpenTelemetry advises for servers that fork. Every request is traced:
under heavy load a full export queue drops spans quietly (the logs say so), so size the collector
for the web's peak.
The outbox relay sends traces and errors too, with the role `relay`. The backend sets `OTEL_SEMCONV_STABILITY_OPT_IN` to include `http` itself, and
replaces `http/dup` there (which would report the old conventions too). To turn either off, empty
its setting and restart. The details are in
[doc 11](../docs/architecture/11-reliability-and-observability.md#opentelemetry-and-sentry-issue-0043).
