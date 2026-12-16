"""Registers this module's models: Django imports an app's models.py at startup.

This module has no tables yet (it keeps heartbeats on the state cache). When it has some, they
live in data/models.py: import each one here, or the app registry, and so the parity test, sees it
only once something else happens to import it."""
