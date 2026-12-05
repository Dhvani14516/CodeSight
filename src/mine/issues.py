"""Fetch issues, pull requests, comments, review comments and timeline events
from the GitHub REST API.

Every API response is cached on disk, so the script is safe to stop and re-run:
it only calls GitHub for pages it has not saved yet.

Usage (from the project folder):
    python -m src.mine.issues --owner pallets --repo flask --census data/flask_census.json
"""
import argparse
import hashlib
import json
import os
import pathlib
import time

import requests
from dotenv import load_dotenv

from src.mine.links import CLOSING

API = "https://api.github.com"
KEEP_EVENTS = {"closed", "reopened", "referenced", "cross-referenced", "merged"}


class GitHub:
    """Small GitHub client: token auth, pagination, rate-limit waits, disk cache."""

    def __init__(self, token, cache_dir):
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self.cache = pathlib.Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.calls = 0          # real requests sent to GitHub in this run
        self.remaining = "?"    # requests left in the current hour

    def _get_page(self, url):
        f = self.cache / (hashlib.sha256(url.encode()).hexdigest() + ".json")
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
        while True:
            r = self.s.get(url, timeout=60)
            self.calls += 1
            self.remaining = r.headers.get("X-RateLimit-Remaining", self.remaining)
            if r.status_code in (403, 429) and (
                    self.remaining == "0" or "rate limit" in r.text.lower()):
                wait = int(r.headers.get("Retry-After", 0)) or max(
                    10, int(r.headers.get("X-RateLimit-Reset", time.time() + 60)) - int(time.time()) + 5)
                print(f"  Rate limit reached. Waiting {wait // 60} min {wait % 60} s ...")
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                print(f"  GitHub error {r.status_code}, retrying in 30 s ...")
                time.sleep(30)
                continue
            break
        if r.status_code in (404, 410):      # deleted or hidden item: remember that
            page = {"data": [], "next": None}
        else:
            r.raise_for_status()
            page = {"data": r.json(), "next": r.links.get("next", {}).get("url")}
        f.write_text(json.dumps(page), encoding="utf-8")
        return page

    def get_all(self, path, **params):
        """GET every page of a list endpoint and return all items."""
        query = "&".join(f"{k}={v}" for k, v in {"per_page": 100, **params}.items())
        url, items = f"{API}{path}?{query}", []
        while url:
            page = self._get_page(url)
            items += page["data"]
            url = page["next"]
        return items


def slim_comment(c, review=False):
    out = {"id": c["id"], "user": (c.get("user") or {}).get("login"),
           "created_at": c["created_at"], "author_association": c.get("author_association"),
           "body": c.get("body") or ""}
    if review:  # PR review comments are attached to a file and a code hunk
        out.update(path=c.get("path"), commit_id=c.get("commit_id"),
                   diff_hunk=(c.get("diff_hunk") or "")[-1500:])
    return out


def slim_event(e):
    out = {"event": e["event"], "created_at": e.get("created_at"),
           "actor": (e.get("actor") or {}).get("login"), "commit_id": e.get("commit_id")}
    if e["event"] == "cross-referenced":   # another issue/PR mentioned this one
        src = (e.get("source") or {}).get("issue") or {}
        out.update(source_number=src.get("number"),
                   source_is_pr="pull_request" in src,
                   source_repo=(src.get("repository") or {}).get("full_name"))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--census", required=True, help="census JSON from link_census.py")
    ap.add_argument("--max-issues", type=int, default=2500, help="issues to fetch details for")
    ap.add_argument("--max-prs", type=int, default=2000, help="PRs to fetch details for")
    ap.add_argument("--out", default=None, help="output .jsonl (default data/<repo>_github.jsonl)")
    args = ap.parse_args()

    load_dotenv()
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token or token.startswith("your-"):
        raise SystemExit("GITHUB_TOKEN is missing in .env")

    gh = GitHub(token, f"data/github_cache/{args.repo}")
    base = f"/repos/{args.owner}/{args.repo}"
    census = json.loads(pathlib.Path(args.census).read_text(encoding="utf-8"))

    # ---- Step 1: list every issue and PR (cheap: 100 per request) ----
    print("Listing all issues and PRs ...")
    items = gh.get_all(f"{base}/issues", state="all", sort="created", direction="asc")
    prs_meta = {p["number"]: p for p in gh.get_all(f"{base}/pulls", state="all", sort="created", direction="asc")}
    issues = {i["number"]: i for i in items if "pull_request" not in i}
    prs = {i["number"]: i for i in items if "pull_request" in i}
    print(f"  {len(issues)} issues, {len(prs)} PRs ({gh.calls} requests)")

    # ---- Step 2: choose which items get full details ----
    # PR text that says "Fixes #N" links a PR to an issue
    pr_closes = {n: sorted({int(x) for x in CLOSING.findall(f"{p['title']}\n{p.get('body') or ''}")})
                 for n, p in prs.items()}
    linked_issues = set(census["closed_numbers"]) | set(census["changelog_issues"])
    for n in census["pr_numbers"] + census["changelog_prs"]:
        linked_issues.update(pr_closes.get(n, []))
    linked_prs = set(census["pr_numbers"]) | set(census["changelog_prs"])

    def pick(pool, linked, cap):
        first = [n for n in sorted(linked, reverse=True) if n in pool]
        rest = [n for n in sorted(pool, reverse=True) if n not in linked]  # newest first
        return set((first + rest)[:cap])

    issue_pick = pick(issues, linked_issues, args.max_issues)
    merged = {n for n, p in prs_meta.items() if p.get("merged_at") and n in prs}
    pr_pick = pick(merged | (linked_prs & set(prs)), linked_prs, args.max_prs)

    est = (len(issue_pick) + sum(issues[n]["comments"] > 0 for n in issue_pick)
           + len(pr_pick) + sum(prs[n]["comments"] > 0 for n in pr_pick))
    print(f"Fetching details for {len(issue_pick)} issues and {len(pr_pick)} PRs "
          f"(about {est} requests; cached ones are skipped)")

    # ---- Step 3: fetch details and write one line per issue/PR ----
    out = pathlib.Path(args.out or f"data/{args.repo}_github.jsonl")
    with out.open("w", encoding="utf-8") as f:
        for k, n in enumerate(sorted(issues) + sorted(prs), 1):
            it = issues.get(n) or prs[n]
            is_pr = n in prs
            rec = {
                "repo": args.repo, "number": n, "kind": "pr" if is_pr else "issue",
                "title": it["title"], "body": it.get("body") or "",
                "state": it["state"], "state_reason": it.get("state_reason"),
                "created_at": it["created_at"], "closed_at": it.get("closed_at"),
                "user": (it.get("user") or {}).get("login"),
                "author_association": it.get("author_association"),
                "labels": [lb["name"] for lb in it.get("labels", [])],
                "details": False,
            }
            if is_pr:
                meta = prs_meta.get(n, {})
                rec.update(merged_at=meta.get("merged_at"),
                           merge_commit_sha=meta.get("merge_commit_sha"),
                           base_branch=(meta.get("base") or {}).get("ref"),
                           closes=pr_closes.get(n, []))
            chosen = n in (pr_pick if is_pr else issue_pick)
            if chosen:
                rec["details"] = True
                rec["comments"] = ([slim_comment(c) for c in gh.get_all(f"{base}/issues/{n}/comments")]
                                   if it["comments"] else [])
                if is_pr:
                    rec["review_comments"] = [slim_comment(c, review=True)
                                              for c in gh.get_all(f"{base}/pulls/{n}/comments")]
                else:
                    rec["timeline"] = [slim_event(e) for e in gh.get_all(f"{base}/issues/{n}/timeline")
                                       if e.get("event") in KEEP_EVENTS]
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if k % 200 == 0:
                print(f"  {k}/{len(issues) + len(prs)} items written "
                      f"({gh.calls} requests this run, {gh.remaining} left this hour)")

    print(f"Done: {len(issues) + len(prs)} items written to {out} ({gh.calls} requests this run)")
    summarize(out)


def summarize(path):
    """Print the links this data adds (they feed the gold set and the graph)."""
    rows = [json.loads(line) for line in open(path, encoding="utf-8")]
    issues = [r for r in rows if r["kind"] == "issue" and r["details"]]
    prs = [r for r in rows if r["kind"] == "pr"]
    # issue numbers that a merged PR says it fixes ("Fixes #N" in the PR text)
    fixed_by_pr = {n for r in prs if r.get("merged_at") for n in r.get("closes", [])}

    def has(r, event, with_commit=False):
        return any(e["event"] == event and (e["commit_id"] or not with_commit) for e in r["timeline"])

    closed_by_commit = sum(has(r, "closed", True) for r in issues)
    referenced = sum(has(r, "referenced", True) for r in issues)
    by_pr = sum(r["number"] in fixed_by_pr for r in issues)
    any_link = sum(has(r, "closed", True) or has(r, "referenced", True) or r["number"] in fixed_by_pr
                   for r in issues)
    print("\n=== GitHub link summary ===")
    print(f"Issues with details:                   {len(issues)}")
    print(f"  closed by a commit (timeline):       {closed_by_commit}")
    print(f"  referenced by a commit (timeline):   {referenced}")
    print(f"  fixed by a merged PR ('Fixes #N'):   {by_pr}")
    print(f"  at least one of these links:         {any_link}")
    print(f"  reopened at least once:              {sum(has(r, 'reopened') for r in issues)}")
    print(f"PRs (all):                             {len(prs)}  (merged: {sum(bool(r.get('merged_at')) for r in prs)})")
    print(f"  PR text says 'Fixes #N':             {sum(bool(r.get('closes')) for r in prs)}")
    print(f"  PRs with review comments:            {sum(bool(r.get('review_comments')) for r in prs)}")

if __name__ == "__main__":
    main()