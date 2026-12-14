"""
The cleanup task's call to the media worker (mu_celery/media_cleanup.py).
No database needed: requests.post is replaced.
"""
import pytest

from mu_celery import media_cleanup as mc


@pytest.fixture(autouse=True)
def worker_settings(settings):
    settings.MEDIA_WORKER_URL = "https://worker.example.org"
    settings.MEDIA_SERVICE_SECRET = "s3cret"


class _Res:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.mark.parametrize("url", ["http://worker.example.org", "ftp://worker.example.org", "worker.example.org"])
def test_worker_url_must_be_https(settings, monkeypatch, url):
    settings.MEDIA_WORKER_URL = url
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: pytest.fail("secret must not be sent"))
    with pytest.raises(mc.WorkerError, match="https"):
        mc._ask_worker_to_delete(["k"])


def test_worker_url_http_allowed_for_localhost(settings, monkeypatch):
    settings.MEDIA_WORKER_URL = "http://localhost:8787"
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _Res({"deleted": ["k"]}))
    assert mc._ask_worker_to_delete(["k"]) == {"k"}


@pytest.mark.parametrize("payload", [None, [], {"deleted": None}, {"deleted": [{"k": 1}]}, ValueError("x")])
def test_bad_worker_answer_is_worker_error(monkeypatch, payload):
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _Res(payload))
    with pytest.raises(mc.WorkerError):
        mc._ask_worker_to_delete(["k"])


def test_redirects_are_not_followed(monkeypatch):
    seen = {}

    def fake_post(*a, **k):
        seen.update(k)
        return _Res({}, status_code=302)

    monkeypatch.setattr(mc.requests, "post", fake_post)
    with pytest.raises(mc.WorkerError, match="HTTP 302"):
        mc._ask_worker_to_delete(["k"])
    assert seen["allow_redirects"] is False


def test_a_worker_failure_fails_the_run_so_the_heartbeat_shows_it(settings, monkeypatch):
    settings.MEDIA_CLEANUP_DRY_RUN = False
    monkeypatch.setattr(mc, "expire_unfinished", lambda dry_run: 3)

    def down(dry_run):
        raise mc.WorkerError("down")

    monkeypatch.setattr(mc, "purge_deleting", down)

    with pytest.raises(mc.WorkerError, match="down"):
        mc.media_cleanup()
