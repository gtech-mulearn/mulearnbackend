#!/usr/bin/env bash
# Run the backend image as built, with its own user, command and HEALTHCHECK, on in-memory SQLite,
# and wait for Docker to report it healthy (issue 0035). CI runs it after building the image:
#
#   docker build -t mulearn:local . && scripts/check_image.sh mulearn:local
#
# DOCKER picks the client (default: docker). podman works too with an image built with
# `podman build --format docker`: its default OCI format drops HEALTHCHECK. It never touches a real
# database: the settings are .env.sample's, with the database settings scripts/test.sh uses.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
image="${1:?usage: scripts/check_image.sh <image>}"
DOCKER="${DOCKER:-docker}"
name="mulearn-image-check-$$"

uid="$("$DOCKER" run --rm "$image" id -u)"
if [ "$uid" != "10001" ]; then
    echo "The image runs as uid $uid, not 10001." >&2
    exit 1
fi
"$DOCKER" run --rm "$image" python -c "import django, gunicorn, MySQLdb"
# What .dockerignore leaves out is out (no env file, so no secret), and the one file the app reads
# from tests/ at run time is in.
"$DOCKER" run --rm "$image" sh -c '
    for path in /app/.env /app/.git /app/docs /app/loadtest /app/tests/test_image.py /app/tests/architecture/test_hygiene.py /app/building_blocks/tests; do
        if [ -e "$path" ]; then echo "The image holds $path." >&2; exit 1; fi
    done
    if [ ! -f /app/tests/architecture/allowlists/legacy_tx_callers.toml ]; then
        echo "The image lacks tests/architecture/allowlists/legacy_tx_callers.toml, which commands read." >&2
        exit 1
    fi'

# .env.sample as an env file Docker accepts: no spaces around "=", none at the end of a value.
env_file="$(mktemp)"
trap '"$DOCKER" rm -f "$name" >/dev/null 2>&1 || true; rm -f "$env_file"' EXIT
sed -E -e 's/^([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=[[:space:]]*/\1=/' -e 's/[[:space:]]+$//' .env.sample \
    | grep -E '^[A-Za-z_][A-Za-z0-9_]*=' >"$env_file"

"$DOCKER" run -d --name "$name" --env-file "$env_file" \
    -e DATABASE_ENGINE=django.db.backends.sqlite3 -e DATABASE_NAME=:memory: \
    -e DATABASE_USER= -e DATABASE_PASSWORD= -e DATABASE_HOST= -e DATABASE_PORT= \
    -e MEDIA_PUBLIC_BASE_URL=http://localhost:9000/media -e MEDIA_SERVICE_SECRET=image-check \
    -e MEDIA_WORKER_URL=http://localhost:8787 -e MEDIA_GRANT_KEY_ID=media-check \
    -e MEDIA_GRANT_PRIVATE_KEY=image-check \
    -e LOGGER_DIR_PATH=/var/log/mulearnbackend \
    --health-interval 2s --health-start-period 1s \
    "$image" >/dev/null

status=starting
for _ in $(seq 1 90); do
    status="$("$DOCKER" inspect --format '{{.State.Health.Status}}' "$name" 2>/dev/null || echo gone)"
    if [ "$status" = healthy ] || [ "$status" = unhealthy ] || [ "$status" = gone ]; then
        break
    fi
    sleep 1
done
if [ "$status" != healthy ]; then
    echo "The container's health check says: $status. Its output:" >&2
    "$DOCKER" logs "$name" >&2 || true
    exit 1
fi

# The image logs to stdout (LOG_OUTPUT=stdout): gunicorn's start-up is there, and no log file was
# written into the log directory the app user owns, which LOGGER_DIR_PATH names above (.env.sample's
# ./logs isn't one the app user could write, so a file written there would fail the start instead).
logs="$("$DOCKER" logs "$name" 2>&1)"
if ! grep -q "Using worker: gthread" <<<"$logs"; then
    echo "gunicorn didn't start gthread workers:" >&2
    echo "$logs" >&2
    exit 1
fi
written="$("$DOCKER" exec "$name" ls -A /var/log/mulearnbackend)"
if [ -n "$written" ]; then
    echo "The app wrote log files although LOG_OUTPUT=stdout: $written" >&2
    exit 1
fi
echo "The image runs as uid 10001, serves /healthz/live with gunicorn and reports healthy."
