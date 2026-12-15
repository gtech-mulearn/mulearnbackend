"""Fail a pull request that touches a core-review path with fewer than two approvals (issue 0029).

    python scripts/two_reviewers.py <owner/repo> <pull request number>

Run by .github/workflows/two-reviewers.yml, which checks out this script from the default branch,
so a pull request can't change the rule it is checked against. It reads the pull request's
files and reviews with the GitHub CLI (GH_TOKEN). Exits 1 when the rule fails.

Only approvals from people with write access to the repository count (permission write, maintain or
admin), as GitHub's own required approvals do: the repository is public, and an organisation member
can have no more than read access to it. Each approver's permission is looked up with
GET /repos/{owner}/{repo}/collaborators/{login}/permission; a lookup that fails doesn't count.
"""

import json
import subprocess
import sys
from collections.abc import Callable
from urllib.parse import quote

REQUIRED = 2
CORE_PATHS = (
    # The base views, the token validator they call, the public-view allowlist and the fitness test that
    # enforces both decide who may call a new endpoint (issue 0026).
    "building_blocks/api/",
    "utils/token_validation.py",
    "tests/architecture/allowlists/public_views.txt",
    "tests/architecture/test_public_views.py",
    "building_blocks/authz/",
    # Service clients: their secrets, and who they may act for (issue 0090).
    "building_blocks/auth/",
    "tests/architecture/test_internal_views.py",
    "building_blocks/messaging/",
    # The fitness test that keeps personal data out of event payloads (ADR-052): a privacy decision.
    "tests/architecture/test_event_payloads.py",
    "modules/contributions/",
    "modules/identity_access/",
    "scripts/deploy.sh",
    ".github/workflows/",
)
# Review states that set a reviewer's decision; a later COMMENTED review leaves it as it was.
DECISIONS = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
# Reviewers whose permission is looked up. Anyone can review a public repository's pull request.
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
# Repository permissions whose approvals count. The API's `permission` field reports maintain as write
# and triage as read; maintain is listed in case it is ever reported as itself.
WRITE_PERMISSIONS = {"admin", "maintain", "write"}


def core_files(files: list[str]) -> list[str]:
    """The files under a core-review path, in the order given."""
    return [
        path
        for path in files
        if any(path == core if not core.endswith("/") else path.startswith(core) for core in CORE_PATHS)
    ]


def can_write(login: str, permission_of: Callable[[str], str]) -> bool:
    """True if ``login`` has write access or more. A failed lookup is False (fail closed), with a warning."""
    try:
        permission = permission_of(login)
    except Exception as error:  # any failure, from the API or in its answer, fails closed
        print(f"warning: couldn't read {login}'s permission, so their approval doesn't count: {error}", file=sys.stderr)
        return False
    return permission in WRITE_PERMISSIONS


def approvals(reviews: list[dict], permission_of: Callable[[str], str]) -> int:
    """How many reviewers with write access have an approval as their latest decision."""
    latest: dict[str, str] = {}
    for review in sorted(reviews, key=lambda r: r["id"]):
        user = review.get("user")  # None for a deleted account
        if not user or user.get("type") != "User" or review.get("author_association") not in TRUSTED:
            continue
        if review["state"] in DECISIONS:
            latest[user["login"]] = review["state"]
    return sum(can_write(login, permission_of) for login, state in latest.items() if state == "APPROVED")


def decide(
    files: list[str], reviews: list[dict], permission_of: Callable[[str], str], unlisted: str | None = None
) -> tuple[bool, str]:
    touched = core_files(files) + ([unlisted] if unlisted else [])
    if not touched:
        return True, "This pull request touches no core-review path: the usual one approval applies."
    count = approvals(reviews, permission_of)
    listed = "\n".join(f"  {path}" for path in touched)
    if count >= REQUIRED:
        return True, f"Core-review paths touched, {count} approvals:\n{listed}"
    return False, (
        f"This pull request touches core-review paths and has {count} of {REQUIRED} required approvals "
        "from people with write access:\n"
        f"{listed}\nAsk a second maintainer to review it (CONTRIBUTING.md, Review rules)."
    )


def _api(path: str):
    """A GitHub API resource: a list endpoint's pages flattened, or a single object."""
    output = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", path], check=True, capture_output=True, text=True
    ).stdout
    pages = json.loads(output)
    if pages and all(isinstance(page, list) for page in pages):
        return [item for page in pages for item in page]
    return pages[0] if len(pages) == 1 else pages


def permission_lookup(repo: str, api) -> Callable[[str], str]:
    """A function that returns a user's permission on ``repo`` (admin, write, read or none)."""

    def permission_of(login: str) -> str:
        return api(f"repos/{repo}/collaborators/{quote(login, safe='')}/permission")["permission"]

    return permission_of


def main(argv: list[str], api=None) -> int:
    api = api or _api
    repo, number = argv
    pull = api(f"repos/{repo}/pulls/{number}")
    listed = api(f"repos/{repo}/pulls/{number}/files?per_page=100")
    # A renamed file counts under its old path too: moving a file out of a core path is a core change.
    files = [path for item in listed for path in (item["filename"], item.get("previous_filename")) if path]
    unlisted = None
    if len(listed) < pull["changed_files"]:
        # GitHub lists at most 3000 files, so the ones it leaves out might touch a core path.
        unlisted = f"(GitHub listed {len(listed)} of the {pull['changed_files']} changed files; the rest count as core)"
    reviews = api(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    ok, message = decide(files, reviews, permission_lookup(repo, api), unlisted=unlisted)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
