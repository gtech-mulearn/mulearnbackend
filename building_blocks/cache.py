"""The two Redis roles: an evictable cache and a non-evicting state store (issue 0071, ADR-043).

- ``caches["default"]`` (``REDIS_CACHE_URL``, key prefix ``be``) holds data that can be rebuilt.
  Losing a key costs a recompute, nothing more, so this instance may evict (``allkeys-lru``).
- ``caches["state"]`` (``REDIS_STATE_URL``, key prefix ``be-state``) holds what must not vanish:
  locks, limiters and throttles, budgets, replay and de-duplication guards. Its instance also
  carries the Celery broker and must run with ``maxmemory-policy noeviction``.

Use ``state`` (below) for anything whose loss is a security or correctness problem; plain
``django.core.cache.cache`` is the evictable one. Unset, both URLs point at today's Redis
(``REDIS_HOST``/``REDIS_PORT``, databases 1 and 2), so nothing moves until they're set.

A down or slow cache Redis is a miss (``IGNORE_EXCEPTIONS`` on ``default``); a down state Redis is
an error, because a lock or a limit that silently does nothing is worse than a failed request.

Never call ``state.clear()``: django-redis clears with FLUSHDB, which ignores the key prefix, and
the state database also holds the Celery broker's queues.
"""

import logging
import secrets

from django.core.cache import caches
from django.utils.connection import ConnectionProxy

logger = logging.getLogger(__name__)

STATE_ALIAS = "state"
CACHE_KEY_PREFIX = "be"
STATE_KEY_PREFIX = "be-state"
# ADR-043: connect within 0.25 s and answer within 0.5 s, so a slow Redis can't hold request threads.
SOCKET_CONNECT_TIMEOUT = 0.25
SOCKET_TIMEOUT = 0.5
# Databases on REDIS_HOST before the split: the cache used 1, the Celery broker 2.
LEGACY_CACHE_DB = 1
LEGACY_STATE_DB = 2
REQUIRED_STATE_POLICY = "noeviction"

# The state alias, resolved per thread on each use like django.core.cache.cache.
state = ConnectionProxy(caches, STATE_ALIAS)


def default_cache_url(host: str, port: int) -> str:
    return f"redis://{host}:{port}/{LEGACY_CACHE_DB}"


def default_state_url(host: str, port: int) -> str:
    return f"redis://{host}:{port}/{LEGACY_STATE_DB}"


def _redis_alias(location: str, prefix: str, *, miss_on_error: bool) -> dict:
    options = {
        "CLIENT_CLASS": "django_redis.client.DefaultClient",
        "SOCKET_CONNECT_TIMEOUT": SOCKET_CONNECT_TIMEOUT,
        "SOCKET_TIMEOUT": SOCKET_TIMEOUT,
    }
    if miss_on_error:
        options["IGNORE_EXCEPTIONS"] = True
    return {"BACKEND": "django_redis.cache.RedisCache", "LOCATION": location, "KEY_PREFIX": prefix, "OPTIONS": options}


def redis_caches(cache_url: str, state_url: str) -> dict:
    """The CACHES setting: the evictable ``default`` alias and the ``state`` alias."""
    return {
        "default": _redis_alias(cache_url, CACHE_KEY_PREFIX, miss_on_error=True),
        STATE_ALIAS: _redis_alias(state_url, STATE_KEY_PREFIX, miss_on_error=False),
    }


def claim(store, key: str, timeout: float) -> str | None:
    """Take ``key`` in ``store`` for ``timeout`` seconds if nobody holds it: the claim's token, or None.

    The token is this claim's alone. Pass it to let_go(), which deletes the key only while it still
    holds that token, so a holder whose claim lapsed (or, on the default cache, was evicted) never
    lets go of a claim another took after it. For a claim that only saves duplicated work, such as
    one build of a shared cache at a time: see let_go() for the one case where two run at once.
    """
    token = secrets.token_hex(16)
    return token if store.add(key, token, timeout=timeout) else None


def let_go(store, key: str, token: str) -> None:
    """Delete ``key`` from ``store`` if it still holds ``token``, from claim().

    A read, then a delete: not one atomic step. Another's claim is deleted only if this one lapses,
    and another is taken, in the moment between the two; two holders then run at once, as they would
    after an eviction.
    """
    if store.get(key) == token:
        store.delete(key)


def _redis_client():
    from django_redis import get_redis_connection

    return get_redis_connection(STATE_ALIAS)


def warn_if_state_evicts(client=None):
    """Log a warning if the state instance may evict keys; return its policy, or None if unknown.

    Called once when a web process or a Celery worker starts. It never raises: an unreachable
    Redis, or one that refuses CONFIG (some managed services do), is logged at INFO and skipped.
    """
    if client is None:
        from django.conf import settings

        backend = settings.CACHES.get(STATE_ALIAS, {}).get("BACKEND", "")
        if not backend.startswith("django_redis."):
            return None
    try:
        client = client if client is not None else _redis_client()
        policy = client.config_get("maxmemory-policy").get("maxmemory-policy")
    except Exception as error:
        logger.info(
            "Couldn't read maxmemory-policy from the state Redis (%s); its eviction policy wasn't checked.",
            type(error).__name__,
        )
        return None
    if isinstance(policy, bytes):
        policy = policy.decode()
    if not policy:
        # Some managed services answer CONFIG GET with nothing rather than an error.
        logger.info("Couldn't read maxmemory-policy from the state Redis (empty reply); it wasn't checked.")
        return None
    if policy != REQUIRED_STATE_POLICY:
        logger.warning(
            "The state Redis (REDIS_STATE_URL) runs with maxmemory-policy %s, not %s: under memory "
            "pressure it can evict locks, rate limits and queued Celery tasks. Set it to %s (ADR-043).",
            policy,
            REQUIRED_STATE_POLICY,
            REQUIRED_STATE_POLICY,
        )
    return policy
