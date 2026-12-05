"""Find links to issues, PRs and other commits in commit messages.

Used by link_census.py (Day 2) and later by graph/build.py (Day 4).
Note: on GitHub, issues and PRs share one number sequence, so "#123" can be
either. Day 3 (GitHub API) tells you which one it is.
"""
import re

# GitHub's closing keywords: fix/fixes/fixed, close/closes/closed, resolve/resolves/resolved
CLOSING = re.compile(
    r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b:?\s+"
    r"(?:(?:https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/)|#)(\d+)",
    re.IGNORECASE,
)
SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")                  # "Fix bug (#1234)" at end of title
MERGE_PR = re.compile(r"^Merge pull request #(\d+)", re.IGNORECASE)
REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})", re.IGNORECASE)
ANY_REF = re.compile(r"(?<![\w&/])#(\d+)\b")                 # any "#123" at all (weak link)


def extract_links(message):
    """Return all links found in one commit message."""
    title = message.splitlines()[0] if message else ""
    closing = sorted({int(n) for n in CLOSING.findall(message)})
    squash = [int(n) for n in SQUASH_PR.findall(title)]
    merge = [int(n) for n in MERGE_PR.findall(title)]
    return {
        "closes": closing,                     # strong: "Fixes #12"
        "pr": sorted(set(squash + merge)),     # the PR this commit came from
        "pr_source": "squash" if squash else ("merge" if merge else None),
        "reverts": REVERTS.findall(message),   # hashes of reverted commits
        "mentions": sorted({int(n) for n in ANY_REF.findall(message)}),  # weak: any "#12"
    }


CHANGES_REF = re.compile(r":(issue|pr):`([^`]+)`")


def changelog_links(text):
    """Find :issue:`123` and :pr:`456` entries in a CHANGES.rst file."""
    issues, prs = set(), set()
    for kind, nums in CHANGES_REF.findall(text):
        for n in re.findall(r"\d+", nums):    # handles :issue:`12, 34`
            (issues if kind == "issue" else prs).add(int(n))
    return sorted(issues), sorted(prs)