"""manage.py flag: set a declared feature flag, with its audit row, or list the flags (issue 0074).

    manage.py flag set contributions.ledger_writes 10 --reason "First 10% of learners" --by <your user id>
    manage.py flag set contributions.ledger_writes off --reason "Drift in reconciliation" --by <your user id>
    manage.py flag list

set takes on (100%), off (0%) or a whole percentage, and writes the feature_flag row and its
feature_flag_change row in one transaction (building_blocks.flags.set_flag). list only reads.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError

from building_blocks import flags

SETTINGS = {"on": 100, "off": 0}


def percent_of(value: str) -> int:
    if value in SETTINGS:
        return SETTINGS[value]
    if value.isdigit() and 0 <= int(value) <= 100:
        return int(value)
    raise CommandError(f"Set a flag on, off or to a whole percentage from 0 to 100, not {value!r}.")


def shown(state: dict | None) -> str:
    if state is None or not state["enabled"]:
        return "off"
    percent = state["rollout_percent"]
    return "on" if percent >= 100 else f"{percent}%"


class Command(BaseCommand):
    help = "Set a declared feature flag on, off or to a percentage, with an audit row; or list the flags."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("set", "list"))
        parser.add_argument("key", nargs="?", help="The flag's key (set).")
        parser.add_argument("setting", nargs="?", help="on, off or a percentage from 0 to 100 (set).")
        parser.add_argument("--reason", help="Why it changes; kept in the audit row (set).")
        parser.add_argument("--by", help="Who changes it, such as your user id; kept in the audit row (set).")

    def handle(self, *args, action, key, setting, reason, by, **options):
        if action == "list":
            self.show_all()
            return
        if key is None or setting is None:
            raise CommandError('Usage: flag set <key> on|off|<percent> --reason "..." --by <who>.')
        if key not in flags.declared():
            raise CommandError(f"No flag {key!r} is declared. manage.py flag list shows the declared flags.")
        percent = percent_of(setting)
        try:
            change = flags.set_flag(key, percent, reason=reason or "", actor=by or "")
        except ValueError as error:
            raise CommandError(str(error)) from None
        except IntegrityError:
            raise CommandError(
                f"Someone else set {key} at the same moment, and nothing was saved: run it again."
            ) from None
        self.stdout.write(f"{key}: {shown(change.before)} -> {shown(change.after)}.")

    def show_all(self):
        rows = {row.flag_key: row for row in self._rows()}
        for key, flag in sorted(flags.declared().items()):
            row = rows.get(key)
            now = "default" if row is None else shown({"enabled": row.enabled, "rollout_percent": row.rollout_percent})
            default = "on" if flag.default else "off"
            flip = "" if flag.flip_by is None else f", flip by {flag.flip_by}"
            self.stdout.write(
                f"{key}: {now} (default {default}; {flag.kind}, owner {flag.owner}, expires {flag.expires}{flip})"
            )
        if not flags.declared():
            self.stdout.write("No flags are declared.")

    @staticmethod
    def _rows():
        from building_blocks.models import FeatureFlag

        return FeatureFlag.objects.all()
