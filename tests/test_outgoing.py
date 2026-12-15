"""scripts/outgoing.py lists the work a clone has not sent out, read from git alone.

Run against a throwaway clone of a throwaway remote: one branch in each state, a
squash-merged one that must count as landed although main never contains its commit,
and a branch stacked on a base that moved on after it was cut.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "outgoing.py"


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(cwd, name, text):
    (Path(cwd) / name).write_text(text)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", f"{name}: {text}")


@pytest.fixture()
def clone(tmp_path):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    for key, value in (
        ("user.name", "t"),
        ("user.email", "t@t"),
        ("core.logAllRefUpdates", "true"),
    ):
        _git(work, "config", key, value)
    _git(work, "remote", "add", "origin", str(remote))
    _commit(work, "a.txt", "one")
    _git(work, "push", "-q", "origin", "main")

    # landed: squash-merged into main, so main never contains its commit
    _git(work, "checkout", "-q", "-b", "fix/squashed", "main")
    _commit(work, "b.txt", "squashed")
    _git(work, "checkout", "-q", "main")
    _git(work, "merge", "-q", "--squash", "fix/squashed")
    _git(work, "commit", "-q", "-m", "squash")
    _git(work, "push", "-q", "origin", "main")

    # waiting: local only
    _git(work, "checkout", "-q", "-b", "fix/waiting", "main")
    _commit(work, "c.txt", "waiting")

    # stacked: cut from a base that then moved on
    _git(work, "checkout", "-q", "-b", "chore/base", "main")
    _commit(work, "d.txt", "base")
    _git(work, "checkout", "-q", "-b", "fix/on-base", "chore/base")
    _commit(work, "e.txt", "child")
    _git(work, "checkout", "-q", "chore/base")
    _commit(work, "f.txt", "base moved on")

    # pushed, and ahead of what was pushed
    _git(work, "checkout", "-q", "-b", "fix/pushed", "main")
    _commit(work, "g.txt", "pushed")
    _git(work, "push", "-q", "origin", "fix/pushed")
    _git(work, "checkout", "-q", "-b", "fix/ahead", "main")
    _commit(work, "h.txt", "pushed part")
    _git(work, "push", "-q", "origin", "fix/ahead")
    _commit(work, "i.txt", "not pushed")
    _git(work, "checkout", "-q", "main")
    _git(work, "fetch", "-q", "origin")
    return work


def _run(cwd, *args):
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--offline", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    rows = {}
    for line in out.stdout.splitlines()[:-1]:
        state, name = line.split()[:2]
        rows[name] = (
            state,
            line.split("(after ")[-1].rstrip(")") if "(after " in line else None,
        )
    return rows, out.stdout.splitlines()[-1]


def test_each_branch_gets_its_state(clone):
    rows, summary = _run(clone, "--all")
    assert rows["fix/squashed"][0] == "landed"
    assert rows["fix/waiting"][0] == "waiting"
    assert rows["chore/base"][0] == "waiting"
    assert rows["fix/on-base"][0] == "waiting"
    assert rows["fix/pushed"][0] == "pushed"
    assert rows["fix/ahead"][0] == "ahead"
    assert summary.startswith(
        "3 waiting to go out, 1 with unpushed commits, 1 on origin"
    )


def test_a_branch_is_stacked_on_the_base_it_was_cut_from_after_the_base_moved(clone):
    rows, _ = _run(clone)
    assert rows["fix/on-base"][1] == "chore/base"
    assert rows["chore/base"][1] is None
    assert rows["fix/waiting"][1] is None


def test_landed_branches_are_counted_not_listed_by_default(clone):
    rows, summary = _run(clone)
    assert "fix/squashed" not in rows
    assert summary.endswith("1 landed")
