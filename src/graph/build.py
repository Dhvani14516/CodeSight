"""Build the base knowledge graph in Neo4j from mined git history and GitHub data.

Nodes: Author, Commit, File, Issue, PullRequest
Edges: AUTHORED, MODIFIED, RENAMED_TO, FIXES, MENTIONS, CONTAINS, CLOSES
Every link edge stores the `source` it came from, so evaluation can hide
exactly the edges that produced a test label.

Safe to re-run: every write uses MERGE, so nothing is duplicated.

Usage (from the project folder, with Neo4j running):
    python -m src.graph.build --repo-path data/repos/flask \
        --commits data/flask_commits.jsonl --github data/flask_github.jsonl
"""
import argparse
import json
import os
import pathlib
import subprocess
import time

from dotenv import load_dotenv
from neo4j import GraphDatabase

from src.mine.links import extract_links

MAX_PR_COMMITS = 50  # merges bringing in more commits than this are branch syncs, not one PR's work


def read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def pr_commits(repo_path, first_parent, pr_parent):
    """Commits that a merge brought in: reachable from the PR side, not from main."""
    out = subprocess.run(
        ["git", "-C", str(repo_path), "rev-list", "--no-merges", f"{first_parent}..{pr_parent}"],
        capture_output=True, text=True, timeout=30, check=True)
    return out.stdout.split()


def prepare(commits, github, repo_path):
    """Turn the JSONL records into row lists, one list per node or edge type."""
    repo = commits[0]["repo"]
    known = {c["hash"] for c in commits}
    issue_nums = {g["number"] for g in github if g["kind"] == "issue"}
    pr_nums = {g["number"] for g in github if g["kind"] == "pr"}

    def fid(path):
        return f"{repo}:{path}"

    def iid(n):
        return f"{repo}#{n}"

    rows = {k: [] for k in ["authors", "commits", "files", "modified", "renamed", "issues",
                            "prs", "fixes", "mentions", "contains", "closes"]}
    authors, files = {}, set()

    # ---- git: authors, commits, files, MODIFIED, RENAMED_TO ----
    for c in commits:
        email = c["author_email"].lower()
        authors[email] = c["author_name"]           # keeps the latest spelling of the name
        rows["commits"].append({"hash": c["hash"], "repo": repo, "message": c["message"],
                                "date": c["author_date"], "is_merge": c["is_merge"],
                                "author_email": email})
        for f in c["files"]:
            path = f["new_path"] or f["old_path"]
            files.add(path)
            rows["modified"].append({"hash": c["hash"], "file_id": fid(path),
                                     "change_type": f["change_type"],
                                     "added": f["added"], "deleted": f["deleted"]})
            if f["change_type"] == "RENAME" and f["old_path"] != f["new_path"]:
                files.add(f["old_path"])
                rows["renamed"].append({"old_id": fid(f["old_path"]), "new_id": fid(f["new_path"]),
                                        "hash": c["hash"], "date": c["author_date"]})

    rows["authors"] = [{"email": e, "name": n} for e, n in authors.items()]
    rows["files"] = [{"id": fid(p), "repo": repo, "path": p} for p in sorted(files)]

    # ---- links found in commit messages ----
    skipped = {"fixes_not_issue": 0, "big_merges": 0}
    merge_pr = {}                                   # merge commit hash -> PR number
    for c in commits:
        links = extract_links(c["message"])
        for n in links["closes"]:
            if n in issue_nums:
                rows["fixes"].append({"hash": c["hash"], "issue_id": iid(n), "source": "commit_message"})
            else:
                skipped["fixes_not_issue"] += 1     # "#N" was a PR or unknown number
        for n in links["pr"]:
            if n in pr_nums:
                src = "squash_title" if links["pr_source"] == "squash" else "merge_title"
                rows["contains"].append({"pr_id": iid(n), "hash": c["hash"], "source": src})
                if c["is_merge"]:
                    merge_pr[c["hash"]] = n

    # ---- GitHub: issues, PRs, CLOSES, timeline links ----
    for g in github:
        base = {"id": iid(g["number"]), "repo": repo, "number": g["number"], "title": g["title"],
                "body": g["body"], "state": g["state"], "user": g["user"],
                "author_association": g["author_association"], "labels": g["labels"],
                "created_at": g["created_at"], "closed_at": g["closed_at"]}
        if g["kind"] == "issue":
            timeline = g.get("timeline", [])
            base.update(state_reason=g["state_reason"], details=g["details"],
                        reopen_count=sum(e["event"] == "reopened" for e in timeline))
            rows["issues"].append(base)
            for e in timeline:
                if e["commit_id"] in known and e["event"] == "closed":
                    rows["fixes"].append({"hash": e["commit_id"], "issue_id": base["id"],
                                          "source": "timeline_closed"})
                elif e["commit_id"] in known and e["event"] == "referenced":
                    rows["mentions"].append({"hash": e["commit_id"], "issue_id": base["id"],
                                             "source": "timeline_referenced"})
        else:
            base.update(merged_at=g.get("merged_at"), merge_commit_sha=g.get("merge_commit_sha"))
            rows["prs"].append(base)
            sha = g.get("merge_commit_sha")
            if g.get("merged_at") and sha in known:
                rows["contains"].append({"pr_id": base["id"], "hash": sha, "source": "api_merge_commit"})
                merge_pr.setdefault(sha, g["number"])
            for n in g.get("closes", []):
                if n in issue_nums:
                    rows["closes"].append({"pr_id": base["id"], "issue_id": iid(n), "source": "pr_text"})

    # ---- commits inside merged PRs (so a PR links to the commits that changed files) ----
    by_hash = {c["hash"]: c for c in commits}
    for h, n in merge_pr.items():
        c = by_hash[h]
        if not c["is_merge"] or len(c["parents"]) < 2:
            continue                                 # squash/rebase: the commit itself is the work
        inside = [x for x in pr_commits(repo_path, c["parents"][0], c["parents"][1]) if x in known]
        if len(inside) > MAX_PR_COMMITS:
            skipped["big_merges"] += 1
            continue
        rows["contains"] += [{"pr_id": iid(n), "hash": x, "source": "merge_parents"} for x in inside]

    return rows, skipped


SCHEMA = [
    "CREATE CONSTRAINT commit_hash IF NOT EXISTS FOR (c:Commit) REQUIRE c.hash IS UNIQUE",
    "CREATE CONSTRAINT file_id IF NOT EXISTS FOR (f:File) REQUIRE f.id IS UNIQUE",
    "CREATE CONSTRAINT issue_id IF NOT EXISTS FOR (i:Issue) REQUIRE i.id IS UNIQUE",
    "CREATE CONSTRAINT pr_id IF NOT EXISTS FOR (p:PullRequest) REQUIRE p.id IS UNIQUE",
    "CREATE CONSTRAINT author_email IF NOT EXISTS FOR (a:Author) REQUIRE a.email IS UNIQUE",
    "CREATE INDEX file_path IF NOT EXISTS FOR (f:File) ON (f.path)",
    "CREATE INDEX issue_number IF NOT EXISTS FOR (i:Issue) ON (i.number)",
    "CREATE INDEX pr_number IF NOT EXISTS FOR (p:PullRequest) ON (p.number)",
]

# One Cypher query per row list. Each runs as: UNWIND $rows AS r ...
LOADERS = [
    ("authors", "MERGE (a:Author {email: r.email}) SET a.name = r.name"),
    ("commits", """
        MERGE (c:Commit {hash: r.hash})
        SET c.repo = r.repo, c.message = r.message, c.date = datetime(r.date), c.is_merge = r.is_merge
        WITH c, r
        MATCH (a:Author {email: r.author_email})
        MERGE (a)-[:AUTHORED]->(c)"""),
    ("files", "MERGE (f:File {id: r.id}) SET f.repo = r.repo, f.path = r.path"),
    ("modified", """
        MATCH (c:Commit {hash: r.hash}) MATCH (f:File {id: r.file_id})
        MERGE (c)-[m:MODIFIED]->(f)
        SET m.change_type = r.change_type, m.added = r.added, m.deleted = r.deleted, m.source = 'git'"""),
    ("renamed", """
        MATCH (o:File {id: r.old_id}) MATCH (n:File {id: r.new_id})
        MERGE (o)-[x:RENAMED_TO {commit: r.hash}]->(n)
        SET x.date = datetime(r.date), x.source = 'git'"""),
    ("issues", """
        MERGE (i:Issue {id: r.id})
        SET i += r, i.created_at = datetime(r.created_at), i.closed_at = datetime(r.closed_at)"""),
    ("prs", """
        MERGE (p:PullRequest {id: r.id})
        SET p += r, p.created_at = datetime(r.created_at), p.closed_at = datetime(r.closed_at),
            p.merged_at = datetime(r.merged_at)"""),
    ("fixes", """
        MATCH (c:Commit {hash: r.hash}) MATCH (i:Issue {id: r.issue_id})
        MERGE (c)-[:FIXES {source: r.source}]->(i)"""),
    ("mentions", """
        MATCH (c:Commit {hash: r.hash}) MATCH (i:Issue {id: r.issue_id})
        MERGE (c)-[:MENTIONS {source: r.source}]->(i)"""),
    ("contains", """
        MATCH (p:PullRequest {id: r.pr_id}) MATCH (c:Commit {hash: r.hash})
        MERGE (p)-[:CONTAINS {source: r.source}]->(c)"""),
    ("closes", """
        MATCH (p:PullRequest {id: r.pr_id}) MATCH (i:Issue {id: r.issue_id})
        MERGE (p)-[:CLOSES {source: r.source}]->(i)"""),
]


def load(driver, rows, batch=1000):
    with driver.session() as s:
        for q in SCHEMA:
            s.run(q).consume()
        for name, query in LOADERS:
            data, start = rows[name], time.time()
            for i in range(0, len(data), batch):
                s.run("UNWIND $rows AS r " + query, rows=data[i:i + batch]).consume()
            print(f"  {name:<9} {len(data):>6} rows  ({time.time() - start:.1f}s)")


def report(driver):
    with driver.session() as s:
        print("\n=== Graph contents ===")
        for r in s.run("MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY label"):
            print(f"  {r['label']:<12} {r['n']:>6}")
        for r in s.run("MATCH ()-[x]->() RETURN type(x) AS type, x.source AS source, count(*) AS n "
                       "ORDER BY type, source"):
            print(f"  {r['type']:<11} {r['source'] or '':<20} {r['n']:>6}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-path", required=True, help="local clone (for merge commit ranges)")
    ap.add_argument("--commits", required=True)
    ap.add_argument("--github", required=True)
    ap.add_argument("--reset", action="store_true", help="delete the whole graph first")
    args = ap.parse_args()

    load_dotenv()
    print("Preparing rows ...")
    rows, skipped = prepare(read_jsonl(args.commits), read_jsonl(args.github), pathlib.Path(args.repo_path))
    print(f"  skipped: {skipped}")

    driver = GraphDatabase.driver(os.environ.get("NEO4J_URI", "bolt://localhost:7687"),
                                  auth=("neo4j", os.environ["NEO4J_PASSWORD"]))
    driver.verify_connectivity()
    if args.reset:
        with driver.session() as s:
            s.run("MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS").consume()
        print("Graph cleared.")
    print("Loading into Neo4j ...")
    load(driver, rows)
    report(driver)
    driver.close()


if __name__ == "__main__":
    main()