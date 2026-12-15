"""Argument types the contributions management commands share."""

import argparse


def whole_number(low: int, high: int | None = None):
    """An argparse type: a whole number from ``low`` to ``high`` (no upper limit if None)."""

    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{value!r} isn't a whole number") from None
        if number < low or (high is not None and number > high):
            limit = f"{low} to {high}" if high is not None else f"at least {low}"
            raise argparse.ArgumentTypeError(f"must be {limit}, not {number}")
        return number

    return parse
