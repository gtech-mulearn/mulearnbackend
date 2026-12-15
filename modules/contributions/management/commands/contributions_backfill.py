"""manage.py contributions_backfill: start the ledger out equal to the wallets (issue 0094).

Run it after contributions_classify. A dry run by default: --no-dry-run writes. Wallets are read in
user-id order, a batch at a time, and each user is one transaction, so a stopped run resumes with
--after-user-id: a user already opened is left alone, so a second run writes nothing.
Users whose opening entry would be below zero are held for review and listed (services/backfill.py).
"""

import argparse

from django.core.management.base import BaseCommand, CommandError

from modules.contributions.management.options import whole_number
from modules.contributions.services.backfill import MAX_PAUSES, MAX_THREADS_RUNNING, Report, backfill_ledger

MAX_BATCH = 5000  # docs/architecture/06-data-and-schema.md: batches of at most 5,000 ids


def _resume(after: str | None) -> str:
    return " Resume with --after-user-id " + after if after is not None else " Run it again to start over."


def summary(report: Report, *, limit: int, after_user_id: str | None) -> list[str]:
    lines = []
    if report.dry_run:
        lines.append("Dry run: nothing was written. Run with --no-dry-run to write.")
    batches = f"{report.batches} batch" + ("" if report.batches == 1 else "es")
    lines.append(f"Read {report.scanned} wallets in {batches}.")
    resume_after = report.last_user_id if report.last_user_id is not None else after_user_id
    if report.finished:
        lines.append("Reached the last wallet.")
    elif report.busy:
        lines.append(
            f"Stopped: Threads_running stayed above {limit} after {MAX_PAUSES} pauses." + _resume(resume_after)
        )
    else:
        lines.append("Stopped at --max-batches." + _resume(resume_after))
    if report.pauses:
        lines.append(f"Paused {report.pauses} times for a busy server.")
    lines.append(f"Already opened, left alone: {report.already_opened}")

    verb = "Would open" if report.dry_run else "Opened"
    lines.append(f"{verb}: {report.opened} users, with {sum(report.entries.values())} entries")
    for entry_type in ("award", "penalty", "opening"):
        if report.entries[entry_type]:
            lines.append(
                f"  {entry_type:<8} {report.entries[entry_type]:>8} entries {report.karma[entry_type]:>12} karma"
            )
    lines.append(f"Rows whose entry the ledger already held: {report.already_in_ledger}")
    if report.gone:
        lines.append(f"Wallets deleted while it ran: {report.gone}")

    lines.append(f"Held for review: {len(report.held)} users")
    for user_id, why in sorted(report.held.items()):
        lines.append(f"  {user_id}: {why}")
    return lines


class Command(BaseCommand):
    help = (
        "Backfill the ledger: an award or penalty entry per classified row that moved a wallet, and "
        "an opening entry per user, so each user's ledger adds up to wallet.karma. A dry run unless "
        "--no-dry-run."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch", type=whole_number(1, MAX_BATCH), default=1000, help=f"Wallets per batch, 1 to {MAX_BATCH}."
        )
        parser.add_argument("--after-user-id", default=None, help="Start after this user id.")
        parser.add_argument("--max-batches", type=whole_number(1), default=None, help="Stop after this many batches.")
        parser.add_argument(
            "--max-threads-running",
            type=whole_number(1),
            default=MAX_THREADS_RUNNING,
            help=f"Pause before a batch while Threads_running is above this (default {MAX_THREADS_RUNNING}); "
            f"stop after {MAX_PAUSES} pauses in a row.",
        )
        parser.add_argument(
            "--dry-run",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Report without writing (the default). --no-dry-run writes.",
        )

    def handle(self, *args, batch, after_user_id, max_batches, max_threads_running, dry_run, **options):
        resume = {"after": after_user_id}

        def progress(report: Report, users: int) -> None:
            resume["after"] = report.last_user_id
            self.stdout.write(f"Batch {report.batches} done: {users} wallets, up to user {report.last_user_id}")

        try:
            report = backfill_ledger(
                after_user_id=after_user_id,
                batch_size=batch,
                max_batches=max_batches,
                dry_run=dry_run,
                max_threads_running=max_threads_running,
                progress=progress,
            )
        except Exception as error:
            after = resume["after"]
            failed = "The first batch" if after is None else f"The batch after user {after}"
            if dry_run:
                raise CommandError(f"{failed} failed: {error}") from error
            # Each user commits on their own, and a second run skips the users already opened.
            raise CommandError(
                f"{failed} failed: {error}. The users opened before it are committed.{_resume(after)}"
            ) from error
        for line in summary(report, limit=max_threads_running, after_user_id=after_user_id):
            self.stdout.write(line)
