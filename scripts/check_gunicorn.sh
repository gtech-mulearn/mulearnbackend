#!/usr/bin/env bash
# Start gunicorn with gunicorn.conf.py on in-memory SQLite, call /healthz/live, then stop it with
# SIGTERM and check that it exits cleanly (issue 0033). CI runs it; it works locally the same way.
#
#   scripts/check_gunicorn.sh
#
# PYTHON picks the interpreter (default: python), PORT the port (default: 8000, as in production).
# Like scripts/test.sh, it overrides the database settings, so it never touches a real database.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
PYTHON="${PYTHON:-python}"
PORT="${PORT:-8000}"

export DATABASE_ENGINE=django.db.backends.sqlite3
export DATABASE_NAME=:memory:
export DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT=
# As the servers will run once nginx fronts them (issues 0045 and 0047).
export REQUEST_DEADLINES=on

# The logging settings fail at startup if the log directory is missing (as in scripts/test.sh).
log_dir="${LOGGER_DIR_PATH:-}"
if [ -z "$log_dir" ] && [ -f .env ]; then
    log_dir="$(sed -n 's/^[[:space:]]*LOGGER_DIR_PATH[[:space:]]*=[[:space:]]*//p' .env | tail -n 1 | tr -d '\r')"
    log_dir="${log_dir%\"}"; log_dir="${log_dir#\"}"; log_dir="${log_dir%\'}"; log_dir="${log_dir#\'}"
fi
mkdir -p "${log_dir:-./logs}"

log="$(mktemp)"
"$PYTHON" -m gunicorn -c gunicorn.conf.py --bind "127.0.0.1:${PORT}" mulearnbackend.wsgi >"$log" 2>&1 &
server=$!
stop() {
    kill -TERM "$server" 2>/dev/null || true
}
trap stop EXIT

body=""
for _ in $(seq 1 60); do
    if ! kill -0 "$server" 2>/dev/null; then
        echo "gunicorn exited before it served a request:" >&2
        cat "$log" >&2
        exit 1
    fi
    if body="$(curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/healthz/live" 2>/dev/null)"; then
        break
    fi
    sleep 1
done
if [ "$body" != '{"status": "ok"}' ]; then
    echo "/healthz/live didn't answer {\"status\": \"ok\"} within 60 s (it answered: ${body:-nothing}):" >&2
    cat "$log" >&2
    exit 1
fi
if ! grep -q "Using worker: gthread" "$log"; then
    echo "gunicorn didn't start gthread workers:" >&2
    cat "$log" >&2
    exit 1
fi

# A deploy stops the server with SIGTERM: it must drain and exit 0 within graceful_timeout (35 s).
trap - EXIT
kill -TERM "$server"
status=0
wait "$server" || status=$?
if [ "$status" -ne 0 ]; then
    echo "gunicorn exited with status $status after SIGTERM:" >&2
    cat "$log" >&2
    exit 1
fi
echo "gunicorn served /healthz/live with gthread workers and stopped cleanly."
