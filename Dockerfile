# The backend image (issue 0035). The first stage compiles what needs compiling; the image that runs
# has no compiler or headers, and runs as the unprivileged user app (uid 10001).

FROM python:3.10-slim-bookworm AS builder
RUN apt-get update -y \
 && apt-get install -y --no-install-recommends build-essential default-libmysqlclient-dev pkg-config \
 && rm -rf /var/lib/apt/lists/*
# Every package goes into one virtualenv, copied whole into the runtime stage at the same path.
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /build
# Every package pinned and hash-checked (issue 0039). Regenerate the lock after changing requirements.txt.
COPY requirements.lock .
# The base image's pip (23.0.1) rejects a dependency with extras (twisted[tls]) in hash mode.
RUN pip install pip==25.1.1 --no-cache-dir \
 && pip install --no-cache-dir --require-hashes -r requirements.lock

FROM python:3.10-slim-bookworm
# libmariadb3 is the client library mysqlclient was built against (default-libmysqlclient-dev in
# Debian bookworm is MariaDB's).
RUN apt-get update -y \
 && apt-get install -y --no-install-recommends libmariadb3 \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 10001 app \
 && useradd --uid 10001 --gid app --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin app
# LOG_OUTPUT=stdout: the logs go to the container runtime, not to files (mulearnbackend/settings.py).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    LOG_OUTPUT=stdout
COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
# The code stays root's, so the app can't change it. The app writes only to the log directory, the
# static and media roots, and /tmp.
COPY . .
RUN mkdir -p /var/log/mulearnbackend /app/assets /app/media \
 && chown app:app /var/log/mulearnbackend /app/assets /app/media
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "/app/deploy/healthcheck.py"]
CMD ["gunicorn", "-c", "gunicorn.conf.py", "mulearnbackend.wsgi"]
