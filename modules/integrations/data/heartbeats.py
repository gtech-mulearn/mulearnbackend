"""Where heartbeats are kept: the state cache, which never evicts (issue 0101, ADR-043).

One entry per client, its latest heartbeat, kept a week: long enough to read a silence of days
back, short enough that a retired client's entry goes.
"""

from building_blocks.cache import state

KEPT_SECONDS = 7 * 24 * 3600


def key(client: str) -> str:
    return f"integrations:heartbeat:{client}"


def save(client: str, fields: dict) -> None:
    state.set(key(client), fields, timeout=KEPT_SECONDS)


def load(client: str) -> dict | None:
    return state.get(key(client))
