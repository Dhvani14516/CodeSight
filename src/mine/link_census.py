"""Day 2: count the commits and the links between commits, issues and PRs.

Usage (from the project folder):
    python -m src.mine.link_census --commits data/flask_commits.jsonl --repo data/repos/flask
"""
import argparse
import json
import pathlib
from collections import Counter

from src.mine.links import changelog_links, extract_links


def pct(n, total):
    return f"{n:>6}  ({100 * n / total:.1f}%)" if total else f"{n:>6}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--commits", required=True, help="JSONL file from git_mine.py")
    ap.add_argument("--repo", required=True, help="path to the local clone (for CHANGES.rst)")
    ap.add_argument("--out", default=None, help="where to save the census JSON")
    args = ap.parse_args()

    commits = [json.loads(line) for line in open(args.commits, encoding="utf-8") if line.strip()]
    total = len(commits)
    non_merge = [c for c in commits if not c["is_merge"]]

    # ---- simple stats ----
    authors = {c["author_email"].lower() for c in commits}
    files = set()
    for c in non_merge:
        for f in c["files"]:
            files.add(f["new_path"] or f["old_path"])
    renames = sum(f["change_type"] == "RENAME" for c in non_merge for f in c["files"])
    func_changes = sum(len(f["changed_methods"]) for c in non_merge for f in c["files"])
    dates = sorted(c["author_date"] for c in commits)

    # ---- link counts ----
    counts = Counter()
    closed_numbers, pr_numbers, reverted = set(), set(), []
    for c in commits:
        links = extract_links(c["message"])
        if links["closes"]:
            counts["closing"] += 1
            closed_numbers.update(links["closes"])
        if links["pr_source"] == "squash":
            counts["squash"] += 1
        if links["pr_source"] == "merge":
            counts["merge"] += 1
        pr_numbers.update(links["pr"])
        if links["reverts"]:
            counts["reverts"] += 1
            reverted += links["reverts"]
        if links["mentions"]:
            counts["any_ref"] += 1
        if links["closes"] or links["pr"]:
            counts["any_strong"] += 1

    changes = pathlib.Path(args.repo) / "CHANGES.rst"
    cl_issues, cl_prs = changelog_links(changes.read_text(encoding="utf-8")) if changes.exists() else ([], [])

    print("=== Repository stats ===")
    print(f"Commits:              {total}  (merges: {total - len(non_merge)})")
    print(f"Authors (by email):   {len(authors)}")
    print(f"Files ever touched:   {len(files)}")
    print(f"File renames:         {renames}")
    print(f"Function changes:     {func_changes}")
    print(f"Date range:           {dates[0][:10]} -> {dates[-1][:10]}")
    print()
    print("=== Link census (commits with each kind of link) ===")
    print(f"'Fixes/Closes/Resolves #N':    {pct(counts['closing'], total)}  -> {len(closed_numbers)} distinct numbers")
    print(f"Squash title '(#N)':           {pct(counts['squash'], total)}")
    print(f"'Merge pull request #N':       {pct(counts['merge'], total)}")
    print(f"  -> distinct PR numbers:      {len(pr_numbers):>6}")
    print(f"'This reverts commit <hash>':  {pct(counts['reverts'], total)}")
    print(f"Any strong link (above):       {pct(counts['any_strong'], total)}")
    print(f"Any '#N' at all (weak):        {pct(counts['any_ref'], total)}")
    print(f"CHANGES.rst :issue: entries:   {len(cl_issues):>6}")
    print(f"CHANGES.rst :pr: entries:      {len(cl_prs):>6}")

    census = {
        "repo": commits[0]["repo"] if commits else None,
        "commits": total, "merges": total - len(non_merge), "authors": len(authors),
        "files": len(files), "renames": renames, "function_changes": func_changes,
        "first_date": dates[0], "last_date": dates[-1],
        "link_counts": dict(counts),
        "closed_numbers": sorted(closed_numbers), "pr_numbers": sorted(pr_numbers),
        "reverted_hashes": reverted,
        "changelog_issues": cl_issues, "changelog_prs": cl_prs,
    }
    out = pathlib.Path(args.out or pathlib.Path(args.commits).with_name(f"{census['repo']}_census.json"))
    out.write_text(json.dumps(census, indent=2), encoding="utf-8")
    print(f"\nSaved to {out}")


if __name__ == "__main__":
    main()