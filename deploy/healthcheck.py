"""The image's HEALTHCHECK: GET /healthz/live on the server in this container (issue 0035).

Standard library only, so the image needs no curl. Exits 0 on a 200 and 1 on anything else,
redirects included (http.client follows none). Django answers 400 to a Host it doesn't allow, so
the request carries HEALTHCHECK_HOST, else the first entry of ALLOWED_HOSTS.
"""

import http.client
import os
import sys


def host() -> str:
    explicit = os.environ.get("HEALTHCHECK_HOST", "").strip()
    if explicit:
        return explicit
    for entry in os.environ.get("ALLOWED_HOSTS", "").split(","):
        entry = entry.strip()
        if entry == "*":
            return "localhost"
        if entry:
            # ".example.com" allows example.com and its subdomains.
            return entry.lstrip(".")
    return "localhost"


def main() -> int:
    port = int(os.environ.get("HEALTHCHECK_PORT", "8000"))
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        connection.request("GET", "/healthz/live", headers={"Host": host()})
        status = connection.getresponse().status
    except OSError as error:
        print(f"healthcheck: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    finally:
        connection.close()
    if status != 200:
        print(f"healthcheck: /healthz/live answered {status}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
