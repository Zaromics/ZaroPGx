#!/usr/bin/env python3
"""List the work in this clone that has not gone out yet.

Every local branch is put in one of four states, read from git alone, so the list
cannot go stale the way a hand-kept one does:

  waiting  not on the remote, and merging it into main would change main
  pushed   on the remote at this commit, and it would still change main
  ahead    on the remote, but this clone has commits the remote branch does not
  landed   main already has everything it changes, or its pull request was merged

"Would change main" is decided by merging, not by ancestry: a squash-merged branch
is never an ancestor of main, but `git merge-tree` of it onto main gives main's own
tree back. When main has since changed the same lines, the merge no longer comes
out clean, so a branch that still looks open is also looked up on GitHub (gh): a
merged pull request from it means it landed.

A branch built on another open branch is shown as stacked on it, which is the order
they have to go out in. The branch it was created from is read from its reflog
("branch: Created from ..."), which still names the base after the base has moved on;
without that record, the nearest open branch it contains is used.

Usage: scripts/outgoing.py [--all] [--offline] [--remote origin] [--main main]
  --all      also list landed branches (by default they are counted, not listed)
  --offline  no fetch and no GitHub lookup
Exits 0; prints nothing but a summary line when nothing is waiting.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional


def git(*args: str, check: bool = True) -> str:
    out = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def is_ancestor(commit: str, of: str) -> bool:
    return (
        subprocess.run(["git", "merge-base", "--is-ancestor", commit, of]).returncode
        == 0
    )


@dataclass
class Branch:
    name: str
    tip: str
    state: str = ""
    ahead_of_main: int = 0
    stacked_on: Optional[str] = None
    date: str = ""
    subject: str = ""


def created_from(name: str) -> Optional[str]:
    """The branch name this branch was created from, as its reflog recorded it."""
    lines = git("reflog", "show", "--format=%gs", f"refs/heads/{name}", check=False)
    first = lines.splitlines()[-1] if lines else ""
    prefix = "branch: Created from "
    return first[len(prefix) :].strip() if first.startswith(prefix) else None


def merged_on_github(name: str) -> bool:
    """Whether a merged pull request came from a branch of this name."""
    out = subprocess.run(
        ["gh", "pr", "list", "--head", name, "--state", "merged", "--json", "number",
         "-q", ".[].number"],
        capture_output=True, text=True,
    )
    return out.returncode == 0 and out.stdout.strip() != ""


def changes_main(main: str, tip: str, main_tree: str) -> bool:
    """Whether merging tip into main would give a tree other than main's own."""
    out = subprocess.run(
        ["git", "merge-tree", "--write-tree", main, tip], capture_output=True, text=True
    )
    if out.returncode != 0:  # a conflict: it certainly changes main
        return True
    return out.stdout.split()[0] != main_tree


def classify(remote: str, main: str, online: bool = True) -> List[Branch]:
    main_ref = f"{remote}/{main}"
    main_tree = git("rev-parse", f"{main_ref}^{{tree}}")
    remote_tips: Dict[str, str] = {}
    for line in git(
        "for-each-ref", "--format=%(refname:short) %(objectname)", f"refs/remotes/{remote}"
    ).splitlines():
        ref, sha = line.split()
        remote_tips[ref[len(remote) + 1 :]] = sha

    branches = []
    for line in git(
        "for-each-ref",
        "--format=%(refname:short)\t%(objectname)\t%(committerdate:short)\t%(subject)",
        "refs/heads",
    ).splitlines():
        name, tip, date, subject = line.split("\t", 3)
        if name == main:
            continue
        b = Branch(name, tip, date=date, subject=subject)
        if not changes_main(main_ref, tip, main_tree) or (
            online and merged_on_github(name)
        ):
            b.state = "landed"
        elif name not in remote_tips:
            b.state = "waiting"
        elif is_ancestor(tip, remote_tips[name]):
            b.state = "pushed"
        else:
            b.state = "ahead"
        b.ahead_of_main = int(git("rev-list", "--count", f"{main_ref}..{tip}"))
        branches.append(b)

    # Stacked: the open branch it was created from, else the nearest open branch
    # whose tip this one contains.
    open_ = [b for b in branches if b.state != "landed"]
    names = {b.name for b in open_}
    for b in open_:
        start = created_from(b.name)
        tips = {o.name: o.tip for o in open_}
        # A base that now contains this branch was recreated from it, not under it.
        if start in names and start != b.name and not is_ancestor(b.tip, tips[start]):
            b.stacked_on = start
            continue
        best = None
        for other in open_:
            if other is b or other.tip == b.tip:
                continue
            if is_ancestor(other.tip, b.tip) and (
                best is None or other.ahead_of_main > best.ahead_of_main
            ):
                best = other
        b.stacked_on = best.name if best else None
    return branches


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--all", action="store_true", help="list landed branches too")
    ap.add_argument("--offline", action="store_true", help="no fetch, no GitHub")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--main", default="main")
    args = ap.parse_args(argv)

    if not args.offline:
        git("fetch", "--quiet", args.remote, check=False)
    branches = classify(args.remote, args.main, online=not args.offline)
    order = {"waiting": 0, "ahead": 1, "pushed": 2, "landed": 3}
    shown = [b for b in branches if args.all or b.state != "landed"]
    shown.sort(key=lambda b: (order[b.state], b.stacked_on or b.name, b.name))
    width = max((len(b.name) for b in shown), default=0)
    for b in shown:
        stack = f"  (after {b.stacked_on})" if b.stacked_on else ""
        print(
            f"{b.state:8} {b.name:{width}}  {b.ahead_of_main:3} commit(s)  "
            f"{b.date}  {b.subject[:60]}{stack}"
        )
    counts = {s: sum(b.state == s for b in branches) for s in order}
    print(
        f"{counts['waiting']} waiting to go out, {counts['ahead']} with unpushed "
        f"commits, {counts['pushed']} on {args.remote} not yet in {args.main}, "
        f"{counts['landed']} landed"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
