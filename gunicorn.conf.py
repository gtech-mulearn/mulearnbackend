"""gunicorn settings for the API: gthread workers behind nginx (issue 0033, ADR-006).

    gunicorn -c gunicorn.conf.py mulearnbackend.wsgi

nginx (deploy/nginx/mulearn.conf) proxies to this on each node. The timeouts are aligned so each
layer gives up after the one behind it: the app's deadline (9 s, 29 s on long admin paths,
building_blocks/request_deadline.py) < nginx's proxy_read_timeout (10 s, 30 s) < the load
balancer's idle timeout (35 s). tests/test_serving_config.py checks them. The app stops only the
requests it can stop safely; one that has changed something runs to its end, even after nginx has
answered 504. gunicorn's timeout doesn't limit a request: in a gthread worker the main thread
answers the heartbeat while the request threads run.

WEB_WORKERS sets the workers per node; ADR-006 gives the formula from the database connection
budget. Each worker runs 4 threads, and each thread can hold a database connection.

No environment is switched to gunicorn yet (issues 0045 and 0047).
"""

import os


def _workers() -> int:
    raw = os.environ.get("WEB_WORKERS", "2")
    try:
        workers = int(raw)
    except ValueError:
        raise ValueError(f"WEB_WORKERS must be a whole number, not {raw!r}.") from None
    if workers < 1:
        raise ValueError(f"WEB_WORKERS must be at least 1, not {workers}.")
    return workers


bind = "0.0.0.0:8000"
worker_class = "gthread"
threads = 4
workers = _workers()

# Seconds. timeout restarts a worker whose main thread stops answering gunicorn's heartbeat.
# graceful_timeout is how long a worker may finish its requests after SIGTERM before it's killed:
# longer than the 30 s nginx waits on admin paths, so a stop never cuts a request nginx still
# waits for. ADR-006 had 25 s, shorter than that. The container's stop timeout must be longer still
# (docker stop -t 40).
timeout = 35
graceful_timeout = 35

# The scheme comes from nginx's X-Forwarded-Proto only (deploy/nginx/mulearn.conf clears the
# others). gunicorn also trusts X-Forwarded-Ssl and X-Forwarded-Protocol by default, and answers 400
# when a client sends two that disagree.
secure_scheme_headers = {"X-FORWARDED-PROTO": "https"}

# Restart each worker after about 2000 requests, at staggered times, to contain slow leaks.
max_requests = 2000
max_requests_jitter = 200

# Access and error logs to stdout and stderr, for the container runtime to collect. The access
# line ends with the request id nginx forwards (X-Request-Id) and the time taken in seconds.
accesslog = "-"
errorlog = "-"
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %({x-request-id}i)s %(L)s'

# Off until the database query at start-up (db/apps.py) moves out (ADR-006, refinements).
preload_app = False

# gunicorn 25.1+ opens a control socket under $HOME by default. Nothing uses it, and the image
# runs as a user without a writable home (issue 0035).
control_socket_disable = True
