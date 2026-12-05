"""Mine a git repo's history into a JSONL file (one commit per line).

Usage (from the project folder):
    python -m src.mine.git_mine --repo data/repos/flask --out data/flask_commits.jsonl
"""
import argparse
import json
import pathlib
import time

from pydriller import Repository


def norm(path):
    """PyDriller gives Windows-style paths on Windows; always use '/'."""
    return path.replace("\\", "/") if path else None


def file_record(mf):
    rec = {
        "old_path": norm(mf.old_path),   # None if the file was added
        "new_path": norm(mf.new_path),   # None if the file was deleted
        "change_type": mf.change_type.name,  # ADD, DELETE, MODIFY, RENAME
        "added": mf.added_lines,
        "deleted": mf.deleted_lines,
        "changed_methods": [],
    }
    # Function-level changes, Python files only (plan: "Python only")
    if (mf.new_path or mf.old_path or "").endswith(".py"):
        try:
            rec["changed_methods"] = sorted({m.name for m in mf.changed_methods})
        except Exception as e:  # a file the parser cannot read: keep going
            rec["methods_error"] = type(e).__name__
    return rec


def commit_record(c, repo_name):
    return {
        "repo": repo_name,
        "hash": c.hash,
        "message": c.msg,
        "author_name": c.author.name,
        "author_email": c.author.email,
        "author_date": c.author_date.isoformat(),
        "committer_date": c.committer_date.isoformat(),
        "parents": c.parents,
        "is_merge": c.merge,
        # Merge commits: skip file details (their changes already appear in
        # the commits being merged, and diffing them is slow and noisy).
        "files": [] if c.merge else [file_record(mf) for mf in c.modified_files],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="path to a local clone")
    ap.add_argument("--out", required=True, help="output .jsonl file")
    ap.add_argument("--limit", type=int, default=0, help="stop after N new commits (0 = all)")
    args = ap.parse_args()

    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    repo_name = pathlib.Path(args.repo).resolve().name

    # Resume support: skip commits that are already in the output file
    done = set()
    if out.exists():
        with out.open(encoding="utf-8") as f:
            done = {json.loads(line)["hash"] for line in f if line.strip()}
        print(f"Resuming: {len(done)} commits already mined")

    start, new = time.time(), 0
    with out.open("a", encoding="utf-8") as f:
        for c in Repository(args.repo).traverse_commits():  # oldest first
            if c.hash in done:
                continue
            f.write(json.dumps(commit_record(c, repo_name), ensure_ascii=False) + "\n")
            new += 1
            if new % 250 == 0:
                f.flush()
                print(f"  {new} commits mined ({time.time() - start:.0f}s)")
            if args.limit and new >= args.limit:
                break

    print(f"Done: {new} new commits written to {out} in {time.time() - start:.0f}s")


if __name__ == "__main__":
    main()