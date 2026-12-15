"""A stand-in for gunicorn behind deploy/nginx/mulearn.conf, for scripts/check_nginx.sh (issue 0033).

    python scripts/nginx_stub_upstream.py PORT SECONDS

- A GET to a /healthz/ path answers at once; any other GET waits SECONDS, then answers 200 with
  the headers nginx forwarded, so the check can see both the timeouts and the headers.
- A GET to a path with /drop/ in it closes the connection without an answer, as a worker that died
  would, so nginx answers 502.
- A POST answers at once with how many body bytes arrived, so the check can see that a body
  reaches the app, on admin paths too.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORWARDED = (
    "Host",
    "X-Forwarded-For",
    "X-Forwarded-Proto",
    "X-Forwarded-Ssl",
    "X-Forwarded-Protocol",
    "X-Real-IP",
    "X-Request-Id",
    "X-Request-Start",
)


def handler(seconds: float):
    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            if "/drop/" in self.path:
                self.close_connection = True
                return
            if not self.path.startswith("/healthz/"):
                time.sleep(seconds)
            self._answer({name: self.headers.get(name) for name in FORWARDED})

        def do_POST(self):
            left = int(self.headers.get("Content-Length") or 0)
            received = 0
            while left:
                chunk = self.rfile.read(min(left, 1 << 16))
                if not chunk:
                    break
                received += len(chunk)
                left -= len(chunk)
            self._answer({"bodyBytes": received})

        def _answer(self, payload):
            body = json.dumps(payload).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # nginx gave up first, which is what the check expects on app paths

        def log_message(self, *args):
            pass

    return Upstream


if __name__ == "__main__":
    port, seconds = int(sys.argv[1]), float(sys.argv[2])
    ThreadingHTTPServer(("127.0.0.1", port), handler(seconds)).serve_forever()
