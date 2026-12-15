"""manage.py replay_dead_letters (--consumer NAME | --id N | --all) [--dry-run] (issue 0063).

Sends open dead letters to their consumer again, oldest first, after the fix is deployed
(building_blocks/messaging/replay.py, docs/runbooks/dead-letters.md). A worker resolves each letter
once its consumer has handled the event, or finds it handled already; one that fails again stays
open with its new error. So the command reports what it sent, not what was handled: the runbook's
query shows what is still open.

- **Choosing letters.** --consumer and --id may be combined. --all takes every consumer's, for
  after an outage, and can't be combined. One of them is required, so a bare command never re-runs
  a consumer that hasn't been fixed.
- **Skipped:** a letter its consumer can't take now (replay.why_not). It stays open.
- **Not sent:** a letter the broker refuses. It stays open, and the command fails at the end.
- **--dry-run** lists what would be sent, and sends nothing.

Safe to repeat: a consumer that has handled the event finds it in its inbox and does nothing.
"""

from django.core.management.base import BaseCommand, CommandError

from building_blocks.messaging import replay
from building_blocks.messaging.models import DeadLetter


class Command(BaseCommand):
    help = "Send open dead letters to their consumer again, after a fix (docs/runbooks/dead-letters.md)."

    def add_arguments(self, parser):
        parser.add_argument("--consumer", help="Only this consumer's letters, such as gamification.apply_karma_change.")
        parser.add_argument("--id", type=int, dest="letter_id", help="Only the dead letter with this id.")
        parser.add_argument("--all", action="store_true", dest="every", help="Every consumer's open letters.")
        parser.add_argument("--dry-run", action="store_true", help="List what would be sent, and send nothing.")

    def handle(self, *args, consumer, letter_id, every, dry_run, **options):
        letters = self._chosen(consumer, letter_id, every)
        if not letters:
            self.stdout.write("No open dead letters to replay.")
            return
        sent, skipped, unsent = 0, 0, []
        for letter in letters:
            reason = replay.why_not(letter)
            if reason is not None:
                skipped += 1
                self._report(letter, f"skipped: {reason}")
            elif dry_run:
                sent += 1
                self._report(letter, "would send")
            else:
                try:
                    replay.send(letter)
                except Exception as error:
                    unsent.append(letter.id)
                    self._report(letter, f"not sent: {error!r}")
                else:
                    sent += 1
                    self._report(letter, "sent")
        summary = f"{'Would send' if dry_run else 'Sent'} {sent} of {len(letters)} open dead letters"
        self.stdout.write(f"{summary}; {skipped} skipped, {len(unsent)} not sent.")
        if sent and not dry_run:
            self.stdout.write("Each is resolved once its consumer handles it; one that fails again stays open.")
        if unsent:
            ids = ", ".join(map(str, unsent))
            raise CommandError(f"The broker refused dead letters {ids}. They stay open: replay them again.")

    def _chosen(self, consumer: str | None, letter_id: int | None, every: bool) -> list[DeadLetter]:
        if every and (consumer is not None or letter_id is not None):
            raise CommandError("--all can't be combined with --consumer or --id.")
        if not every and consumer is None and letter_id is None:
            raise CommandError("Choose the letters: --consumer <name>, --id <n>, or --all for every consumer's.")
        letters = DeadLetter.objects.filter(resolved_at__isnull=True).order_by("id")
        if consumer is not None:
            letters = letters.filter(consumer=consumer)
        if letter_id is not None:
            letter = DeadLetter.objects.filter(id=letter_id).first()
            if letter is None:
                raise CommandError(f"There is no dead letter {letter_id}.")
            if letter.resolved_at is not None:
                raise CommandError(
                    f"Dead letter {letter_id} was resolved at {letter.resolved_at:%Y-%m-%d %H:%M:%S} UTC."
                )
            if consumer is not None and letter.consumer != consumer:
                raise CommandError(f"Dead letter {letter_id} is {letter.consumer}'s, not {consumer}'s.")
            letters = letters.filter(id=letter_id)
        return list(letters)

    def _report(self, letter: DeadLetter, outcome: str) -> None:
        event_type = letter.envelope.get("type") if isinstance(letter.envelope, dict) else None
        self.stdout.write(
            f"dead letter {letter.id}: {letter.consumer}, event {letter.event_id} ({event_type}),"
            f" parked {letter.created_at:%Y-%m-%d %H:%M} UTC after {letter.attempts} attempts: {outcome}"
        )
