#!/usr/bin/env bash
# Run deploy/nginx/mulearn.conf in the official nginx image, in front of a stub upstream that takes
# 12 s to answer a GET (scripts/nginx_stub_upstream.py), and check what the config promises
# (issue 0033):
#   - an app path is cut off with 504 after 10 s;
#   - a long admin path (ADMIN_PATHS) gets its answer, since it has 30 s, and a POST's body gets
#     through to it;
#   - nginx's own 504, 502 (on an admin path too) and 413 are the app's JSON envelope, with the CORS
#     headers and the request id;
#   - bodies over 10 MB are refused, except up to 21 MB on the muComics chapter upload;
#   - /healthz/live answers at once;
#   - the request id, the client address and the time nginx passed the request on are forwarded, a malformed
#     request id is replaced, and a caller's X-Forwarded-Ssl and X-Forwarded-Protocol are not.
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
curl -s -D "$work/app_headers" -o "$work/app_body" -w "%{http_code} %{time_total}\n" --max-time 40 \
    -H "X-Request-Id: check-0033-app" "$base/api/v1/dashboard/task/list/" >"$app_out" &
app=$!
curl -s -o "$work/admin_body" -w "%{http_code} %{time_total}\n" --max-time 40 \
    -H "X-Request-Id: check-0033-admin" -H "X-Forwarded-For: 203.0.113.7" -H "X-Request-Start: t=1" \
    -H "X-Forwarded-Ssl: on" -H "X-Forwarded-Protocol: ssl" \
    "$base/api/v1/dashboard/karma-voucher/import/" >"$admin_out" &
admin=$!
wait "$app" "$admin" || true

read -r status seconds <"$app_out"
expect "app path (10 s limit)" 504 9.5 11 "$status" "$seconds"
read -r status seconds <"$admin_out"
expect "admin path (30 s limit)" 200 11.5 14 "$status" "$seconds"

forwarded="$(cat "$work/admin_body")"
python3 - "$forwarded" <<'EOF' || failed=1
import json, re, sys, time
headers = json.loads(sys.argv[1])
problems = []
# nginx's own time replaces the caller's "t=1"; the stub answered 12 s after receiving the request.
start = re.fullmatch(r"t=(\d+\.\d{3})", headers.get("X-Request-Start") or "")
if not start or not 0 <= time.time() - float(start.group(1)) <= 60:
    problems.append(f"X-Request-Start is {headers.get('X-Request-Start')!r}, not nginx's own time")
if headers.get("X-Request-Id") != "check-0033-admin":
    problems.append(f"X-Request-Id is {headers.get('X-Request-Id')!r}, not the caller's")
if headers.get("X-Forwarded-For") != "203.0.113.7, 127.0.0.1":
    problems.append(f"X-Forwarded-For is {headers.get('X-Forwarded-For')!r}, not the caller's chain plus nginx's peer")
if headers.get("X-Forwarded-Proto") != "http":
    problems.append(f"X-Forwarded-Proto is {headers.get('X-Forwarded-Proto')!r}")
for name in ("X-Forwarded-Ssl", "X-Forwarded-Protocol"):
    if headers.get(name) is not None:
        problems.append(f"the caller's {name} reached the app: {headers.get(name)!r}")
for problem in problems:
    print(f"FAILED: {problem}", file=sys.stderr)
if not problems:
    print("ok: the request id, the client address chain, the scheme and nginx's time are forwarded; the caller's other scheme headers aren't")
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

# nginx's own errors: the app's JSON envelope, readable cross-origin, naming the request.
json_error() {  # json_error NAME STATUS CODE REQUEST_ID HEADERS_FILE BODY_FILE ACTUAL_STATUS
    python3 - "$@" <<'PY' || failed=1
import json, sys
name, status, code, request_id, headers_file, body_file, actual = sys.argv[1:]
problems = []
headers = {}
for line in open(headers_file, encoding="latin-1").read().splitlines()[1:]:
    key, _, value = line.partition(":")
    if value:
        headers[key.strip().lower()] = value.strip()
try:
    body = json.load(open(body_file))
except ValueError:
    body = None
    problems.append(f"the body isn't JSON: {open(body_file, errors='replace').read()[:200]!r}")
if actual != status:
    problems.append(f"answered {actual}, not {status}")
if body is not None:
    expected = {"hasError": True, "statusCode": int(status), "code": code, "response": {}, "requestId": request_id}
    for key, value in expected.items():
        if body.get(key) != value:
            problems.append(f"{key} is {body.get(key)!r}, not {value!r}")
    message = body.get("message") or {}
    if message.get("fields") != {} or len(message.get("general") or []) != 1:
        problems.append(f"message is {message!r}")
wanted = {
    "content-type": "application/json",
    "access-control-allow-origin": "*",
    "access-control-expose-headers": "X-Request-Id, Retry-After",
    "x-request-id": request_id,
    "cache-control": "no-store",
}
for key, value in wanted.items():
    if headers.get(key) != value:
        problems.append(f"header {key} is {headers.get(key)!r}, not {value!r}")
for problem in problems:
    print(f"FAILED: {name}: {problem}", file=sys.stderr)
if not problems:
    print(f"ok: {name} is the JSON envelope, with CORS and the request id")
sys.exit(1 if problems else 0)
PY
}

read -r status _ <"$app_out"
json_error "nginx's 504 on an app path" 504 gateway_timeout check-0033-app "$work/app_headers" "$work/app_body" "$status"

status="$(curl -s -D "$work/h" -o "$work/b" -w "%{http_code}" --max-time 10 -H "X-Request-Id: check-0033-drop" \
    "$base/api/v1/dashboard/karma-voucher/import/drop/")"
json_error "nginx's 502 on an admin path" 502 bad_gateway check-0033-drop "$work/h" "$work/b" "$status"

head -c 11000000 /dev/zero >"$work/11mb"
status="$(curl -s -D "$work/h" -o "$work/b" -w "%{http_code}" --max-time 30 -H "X-Request-Id: check-0033-big1" \
    --data-binary @"$work/11mb" "$base/api/v1/dashboard/task/list/")"
json_error "nginx's 413 for 11 MB on an app path" 413 payload_too_large check-0033-big1 "$work/h" "$work/b" "$status"

# Bodies that are let through reach the app whole.
posted() {  # posted NAME FILE URL
    local status bytes want
    want="$(wc -c <"$2" | tr -d ' ')"
    status="$(curl -s -o "$work/b" -w "%{http_code}" --max-time 30 --data-binary @"$2" "$3")"
    bytes="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("bodyBytes"))' "$work/b" 2>/dev/null || true)"
    if [ "$status" = 200 ] && [ "$bytes" = "$want" ]; then
        echo "ok: $1 reached the app whole ($bytes bytes)"
    else
        echo "FAILED: $1 answered $status with $bytes of $want bytes: $(head -c 200 "$work/b")" >&2
        failed=1
    fi
}
head -c 2000000 /dev/zero >"$work/2mb"
posted "a 2 MB POST to an admin path" "$work/2mb" "$base/api/v1/dashboard/karma-voucher/import/"
head -c 15000000 /dev/zero >"$work/15mb"
posted "a 15 MB muComics chapter upload" "$work/15mb" "$base/api/v1/muComics/chapters/upload-url/"
head -c 23000000 /dev/zero >"$work/23mb"
status="$(curl -s -D "$work/h" -o "$work/b" -w "%{http_code}" --max-time 30 -H "X-Request-Id: check-0033-big2" \
    --data-binary @"$work/23mb" "$base/api/v1/muComics/chapters/upload-url/")"
json_error "nginx's 413 for 23 MB on the muComics upload" 413 payload_too_large check-0033-big2 "$work/h" "$work/b" "$status"

# A malformed caller id is replaced by nginx's own, as the app would replace it.
curl -s -o "$work/b" --max-time 5 -H 'X-Request-Id: bad id"' "$base/healthz/live"
if python3 -c 'import json, re, sys; sys.exit(not re.fullmatch(r"[0-9a-f]{32}", json.load(open(sys.argv[1]))["X-Request-Id"] or ""))' \
    "$work/b"; then
    echo "ok: a malformed request id is replaced by nginx's"
else
    echo "FAILED: a malformed request id was forwarded as: $(cat "$work/b")" >&2
    failed=1
fi

exit "$failed"
