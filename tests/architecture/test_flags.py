"""No declared flag is overdue (issue 0074, ADR-031).

A release flag is temporary: once its expiry date passes, CI fails until the flag and its old
path are removed, or its owner moves the date. A shadow flag must flip by its flip_by date, so a
safeguard can't stay in shadow indefinitely. The dates are business (IST) dates.

Every installed app's flags.py is imported at startup (building_blocks.flags.discover), so the
declarations below are all of them.
"""

from building_blocks import clock, flags


def test_no_declared_flag_is_overdue():
    today = clock.now().astimezone(clock.BUSINESS_TZ).date()
    assert flags.overdue(flags.declared().values(), today) == []


def test_every_declared_flag_has_a_kind_an_owner_and_an_expiry():
    for flag in flags.declared().values():
        assert flag.kind in flags.KINDS and flag.owner and flag.expires, flag
        assert flag.kind != "shadow" or flag.flip_by is not None, flag
