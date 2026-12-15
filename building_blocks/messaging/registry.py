"""Which consumers take each event type, and which versions of it (issue 0062, ADR-005).

A consumer subscribes to an event class. It accepts the class's VERSION unless it lists others:

    @subscribe(KarmaAwarded)
    @consumer("gamification.apply_karma_change", queue="projections")
    def on_karma_awarded(envelope: dict) -> None: ...

    @subscribe(KarmaAwarded, accepts={1, 2})   # while producers move from v1 to v2

- **Keys are the short EVENT_TYPE** (contributions.karma_awarded). The dispatch task reads it, and
  the version, from the envelope's CloudEvents type with parse_type.
- **consumers_for(type, version)** are the subscribers that accept that version. A subscriber that
  doesn't gets a dead letter instead (dispatch.py), so no delivery is dropped silently.
- **A type with no subscriber** is only counted (docs/architecture/05-events-and-background-work.md).
- **Registered at import.** A module's consumers are in its tasks.py (04-module-rules.md), which
  Celery's autodiscovery imports in every worker, so every worker knows every subscription.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Subscription:
    consumer: str
    accepts: frozenset[int]

    @property
    def versions(self) -> str:
        """The versions it takes, as text: "v1, v2"."""
        return ", ".join(f"v{version}" for version in sorted(self.accepts))


# Short event type -> consumer name -> its subscription.
_subscriptions: dict[str, dict[str, Subscription]] = {}


def _versions(event_cls, accepts) -> frozenset[int]:
    versions = frozenset({event_cls.VERSION} if accepts is None else accepts)
    if not versions or any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in versions):
        raise ValueError(f"accepts must name versions from 1, not {accepts!r}")
    return versions


def subscribe(event_cls, accepts=None):
    """Subscribe the consumer below (made with @consumer) to ``event_cls``'s type, for ``accepts``."""
    event_type = event_cls.EVENT_TYPE
    versions = _versions(event_cls, accepts)

    def decorate(task):
        name = getattr(task, "consumer_name", None)
        if name is None:
            raise TypeError("@subscribe goes above @consumer(...), which names the consumer.")
        by_consumer = _subscriptions.setdefault(event_type, {})
        existing = by_consumer.get(name)
        if existing is not None and existing.accepts != versions:
            raise ValueError(
                f"{name} already takes {event_type} versions {sorted(existing.accepts)}, not {sorted(versions)}."
            )
        by_consumer[name] = Subscription(name, versions)
        return task

    return decorate


def subscriptions(event_type: str) -> list[Subscription]:
    """Every subscriber to ``event_type``, whatever versions it accepts, by name."""
    return sorted(_subscriptions.get(event_type, {}).values(), key=lambda subscription: subscription.consumer)


def subscription_of(consumer: str, event_type: str) -> Subscription | None:
    """``consumer``'s subscription to ``event_type``, or None if it has none."""
    return _subscriptions.get(event_type, {}).get(consumer)


def consumers_for(event_type: str, version: int) -> list[str]:
    """The consumers that take ``version`` of ``event_type``."""
    return [subscription.consumer for subscription in subscriptions(event_type) if version in subscription.accepts]
