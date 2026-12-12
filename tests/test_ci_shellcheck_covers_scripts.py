"""Every shell script in the repository is under one of CI's shellcheck steps.

The steps name their files by glob. A script added somewhere the globs do not reach
-- a new directory under scripts/, a helper without `.sh` -- is checked by nothing,
and nothing says so. The scripts are found the way shellcheck would care about them:
tracked, and either named `*.sh` or starting with a shell shebang.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
SHEBANG = re.compile(rb"^#!\s*\S*(?:/|env\s+)(?:ba|da|k)?sh\b")


def _tracked() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [name for name in out.decode().split("\0") if name]


def _shell_scripts() -> set[str]:
    found = set()
    for name in _tracked():
        path = ROOT / name
        if not path.is_file() or path.is_symlink():
            continue
        if name.endswith(".sh"):
            found.add(name)
            continue
        with path.open("rb") as handle:
            if SHEBANG.match(handle.readline(128)):
                found.add(name)
    return found


def _checked() -> set[str]:
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    checked = set()
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            command = " ".join(str(step.get("run", "")).split())
            if " shellcheck " not in f" {command} ":
                continue
            words = shlex.split(command)
            for word in words[words.index("shellcheck") + 1 :]:
                if word.startswith("-"):
                    continue
                checked.update(
                    str(p.relative_to(ROOT)) for p in ROOT.glob(word) if p.is_file()
                )
    return checked


def test_every_shell_script_is_shellchecked():
    checked = _checked()
    assert checked, "no shellcheck step names any file"
    assert sorted(_shell_scripts() - checked) == []


def test_the_scripts_are_found_at_all():
    """The finder above is what makes the first test mean anything."""
    scripts = _shell_scripts()
    assert "bootstrap.sh" in scripts
    assert "pipelines/pgx/bin/input-args" in scripts  # shebang, no extension
