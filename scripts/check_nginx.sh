#!/usr/bin/env bash
# Run deploy/nginx/mulearn.conf in the official nginx image, in front of a stub upstream that takes
# 12 s to answer, and check what the config promises (issue 0033):
#   - an app path is cut off with 504 after 10 s;
#   - a long admin path (ADMIN_PATHS) gets its answer, since it has 30 s;
#   - /healthz/live answers at once;
#   - the request id and the client address are forwarded.
#
#   scripts/check_nginx.sh
#
# Needs docker or podman (CONTAINER_RUNTIME picks one) and python3. The config listens on 80 and
# proxies to 8000; the check runs a copy on unprivileged ports (NGINX_PORT, UPSTREAM_PORT).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
RUNTIME="${CONTAINER_RUNTIME:-$(command -v docker || command -v podman || true)}"
IMAGE="${NGINX_IMAGE:-docker.io/library/nginx:1.30-alpine}"
NGINX_PORT="${NGINX_PORT:-18080}"
UPSTREAM_PORT="${UPSTREAM_PORT:-18000}"
NAME="mulearn-nginx-check-$$"
if [ -z "$RUNTIME" ]; then
    echo "Needs docker or podman." >&2
    exit 1
fi

work="$(mktemp -d)"
sed -e "s/listen 80;/listen ${NGINX_PORT};/" -e "s/server 127.0.0.1:8000;/server 127.0.0.1:${UPSTREAM_PORT};/" \
    deploy/nginx/mulearn.conf >"$work/default.conf"
grep -q "listen ${NGINX_PORT};" "$work/default.conf" && grep -q "127.0.0.1:${UPSTREAM_PORT};" "$work/default.conf" || {
    echo "Couldn't move the config to the check's ports: its listen or upstream line changed." >&2
    exit 1
}

python3 scripts/nginx_stub_upstream.py "$UPSTREAM_PORT" 12 &
stub=$!
cleanup() {
    "$RUNTIME" rm -f "$NAME" >/dev/null 2>&1 || true
    kill "$stub" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

"$RUNTIME" run -d --name "$NAME" --network host \
    -v "$work/default.conf:/etc/nginx/conf.d/default.conf:ro,Z" "$IMAGE" >/dev/null

base="http://127.0.0.1:${NGINX_PORT}"
for _ in $(seq 1 30); do
    curl -fsS --max-time 2 "$base/healthz/live" >/dev/null 2>&1 && break
    sleep 1
done
"$RUNTIME" exec "$NAME" nginx -t -q

failed=0
expect() {  # expect NAME STATUS MIN_SECONDS MAX_SECONDS ACTUAL_STATUS ACTUAL_SECONDS
    if [ "$5" = "$2" ] && awk -v t="$6" -v lo="$3" -v hi="$4" 'BEGIN { exit !(t >= lo && t <= hi) }'; then
        echo "ok: $1 answered $5 after ${6} s"
    else
        echo "FAILED: $1 answered $5 after ${6} s; expected $2 after $3 to $4 s" >&2
        failed=1
    fi
}

# The two slow calls run side by side, so the check takes about 12 s, not 22.
app_out="$work/app" admin_out="$work/admin"
curl -s -o /dev/null -w "%{http_code} %{time_total}\n" --max-time 40 "$base/api/v1/dashboard/task/list/" >"$app_out" &
app=$!
curl -s -o "$work/admin_body" -w "%{http_code} %{time_total}\n" --max-time 40 \
    -H "X-Request-Id: check-0033-admin" -H "X-Forwarded-For: 203.0.113.7" \
    "$base/api/v1/dashboard/karma-voucher/import/" >"$admin_out" &
admin=$!
wait "$app" "$admin" || true

read -r status seconds <"$app_out"
expect "app path (10 s limit)" 504 9.5 11 "$status" "$seconds"
read -r status seconds <"$admin_out"
expect "admin path (30 s limit)" 200 11.5 14 "$status" "$seconds"

forwarded="$(cat "$work/admin_body")"
python3 - "$forwarded" <<'EOF' || failed=1
import json, sys
headers = json.loads(sys.argv[1])
problems = []
if headers.get("X-Request-Id") != "check-0033-admin":
    problems.append(f"X-Request-Id is {headers.get('X-Request-Id')!r}, not the caller's")
if headers.get("X-Forwarded-For") != "203.0.113.7, 127.0.0.1":
    problems.append(f"X-Forwarded-For is {headers.get('X-Forwarded-For')!r}, not the caller's chain plus nginx's peer")
if headers.get("X-Forwarded-Proto") != "http":
    problems.append(f"X-Forwarded-Proto is {headers.get('X-Forwarded-Proto')!r}")
for problem in problems:
    print(f"FAILED: {problem}", file=sys.stderr)
if not problems:
    print("ok: the request id, the client address chain and the scheme are forwarded")
sys.exit(1 if problems else 0)
EOF

read -r status seconds < <(curl -s -o "$work/health_body" -w "%{http_code} %{time_total}\n" --max-time 5 "$base/healthz/live")
expect "/healthz/live" 200 0 1 "$status" "$seconds"
# Without an X-Request-Id of its own, the request gets nginx's: 32 hex digits, which the app keeps.
if python3 -c 'import json, re, sys; sys.exit(not re.fullmatch(r"[0-9a-f]{32}", json.load(open(sys.argv[1]))["X-Request-Id"] or ""))' \
    "$work/health_body"; then
    echo "ok: a request without an id gets nginx's"
else
    echo "FAILED: a request without an id was forwarded with: $(cat "$work/health_body")" >&2
    failed=1
fi

exit "$failed"
