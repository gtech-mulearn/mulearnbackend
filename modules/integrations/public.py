"""The only functions other modules may call (keep it under 25 names).

It imports its parameter and return types from contracts.py and never defines them."""

from modules.integrations.selectors.heartbeat import last_heartbeat

# Recording one is the heartbeat endpoint's job alone (api/internal_views.py): it isn't offered here.
__all__ = ["last_heartbeat"]
