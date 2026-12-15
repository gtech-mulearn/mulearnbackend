"""A stand-in for gunicorn behind deploy/nginx/mulearn.conf, for scripts/check_nginx.sh (issue 0033).

    python scripts/nginx_stub_upstream.py PORT SECONDS

/healthz/ paths answer at once. Every other path waits SECONDS, then answers 200 with the
headers nginx forwarded, so the check can see both the timeouts and the headers.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORWARDED = ("Host", "X-Forwarded-For", "X-Forwarded-Proto", "X-Real-IP", "X-Request-Id")


def handler(seconds: float):
    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            if not self.path.startswith("/healthz/"):
                time.sleep(seconds)
            body = json.dumps({name: self.headers.get(name) for name in FORWARDED}).encode()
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
