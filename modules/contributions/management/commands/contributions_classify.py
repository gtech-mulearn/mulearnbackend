"""manage.py contributions_classify: give the karma rows written before the ledger their source,
source_ref, status and award_generation (issue 0093), the first step of the backfill.

A dry run by default: --no-dry-run writes. Rows are read in id order, and each batch is its own
transaction. Each batch prints the id to resume after (--after-id), and a second run writes nothing.
Collisions and invalid references are reported and left unclassified (services/classify.py).
"""

import argparse
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from modules.contributions.services.classify import Report, classify_karma_log

MAX_BATCH = 10_000  # a batch holds its rows' locks until it commits
LISTED = 200  # collisions and invalid rows listed one by one; the counts cover them all


def whole_number(low: int, high: int | None = None):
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


def summary(report: Report) -> list[str]:
    lines = []
    if report.dry_run:
        lines.append("Dry run: nothing was written. Run with --no-dry-run to write.")
    batches = f"{report.batches} batch" + ("" if report.batches == 1 else "es")
    lines.append(f"Scanned {report.scanned} rows in {batches}.")
    if report.finished:
        lines.append("Reached the end of the table.")
    else:
        lines.append(f"Stopped before the end of the table. Resume with --after-id {report.last_id}")
    lines.append(f"Already classified, left alone: {report.already_classified}")

    verb = "Would classify" if report.dry_run else "Classified"
    lines.append(f"{verb}: {sum(report.classified.values())}")
    for (source, status), rows in sorted(report.classified.items()):
        note = "  (negative-karma penalties)" if status == "rejected" else ""
        lines.append(f"  {source:<8} {status:<14} {rows}{note}")
    if report.not_a_message:
        lines.append(f"  of the legacy rows, task_message_id isn't a Discord message: {report.not_a_message}")

    collisions = sorted(report.collisions.values(), key=lambda each: (each.source, each.source_ref))
    lines.append(f"Collisions, left unclassified: {len(report.collided)} rows, {len(collisions)} references")
    for kind, references in sorted(Counter(each.kind for each in collisions).items()):
        lines.append(f"  {kind}: {references} references")
    for collision in collisions[:LISTED]:
        lines.append(f"  {collision.source_ref} ({collision.kind}): {', '.join(sorted(collision.row_ids))}")
    if len(collisions) > LISTED:
        lines.append(f"  ... and {len(collisions) - LISTED} more references")

    lines.append(f"Invalid references, left unclassified: {len(report.invalid)} rows")
    for row_id, why in sorted(report.invalid.items())[:LISTED]:
        lines.append(f"  {row_id}: {why}")
    if len(report.invalid) > LISTED:
        lines.append(f"  ... and {len(report.invalid) - LISTED} more rows")
    return lines


class Command(BaseCommand):
    help = (
        "Classify the karma rows written before the ledger (source, source_ref, status, "
        "award_generation). A dry run unless --no-dry-run."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch", type=whole_number(1, MAX_BATCH), default=5000, help=f"Rows per batch, 1 to {MAX_BATCH}."
        )
        parser.add_argument("--after-id", default=None, help="Start after this karma_activity_log id.")
        parser.add_argument("--max-batches", type=whole_number(1), default=None, help="Stop after this many batches.")
        parser.add_argument(
            "--dry-run",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Report without writing (the default). --no-dry-run writes.",
        )

    def handle(self, *args, batch, after_id, max_batches, dry_run, **options):
        resume = {"after": after_id}

        def progress(report: Report, rows: int) -> None:
            resume["after"] = report.last_id
            done = "read" if report.dry_run else "committed"
            self.stdout.write(f"Batch {report.batches} {done}: {rows} rows, up to id {report.last_id}")

        try:
            report = classify_karma_log(
                after_id=after_id, batch_size=batch, max_batches=max_batches, dry_run=dry_run, progress=progress
            )
        except Exception as error:
            after = resume["after"]
            failed = "The first batch" if after is None else f"The batch after id {after}"
            if dry_run:
                raise CommandError(f"{failed} failed: {error}") from error
            resumable = "" if after is None else f" The batches before it are committed: resume with --after-id {after}"
            raise CommandError(f"{failed} failed and was rolled back: {error}.{resumable}") from error
        for line in summary(report):
            self.stdout.write(line)
