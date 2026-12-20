"""The PyPGx bundle is checked against its pinned commit at container start too.

Dockerfile.pypgx clones pypgx-bundle at build time and checks the commit
(ARG PYPGX_BUNDLE_COMMIT). setup_pypgx.sh, the image's CMD, then compared
`git describe --tags` with the installed pypgx version and, when they differed or
the bundle was missing, deleted it and cloned `--branch <version>` (falling back to
0.28.0) with no commit check: a moved tag, or a pypgx pin bumped without the
bundle, ran PyPGx on whatever the clone held. The start-time path now goes through
pypgx_bundle.sh, which accepts only the pinned commit and refuses otherwise.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYPGX = ROOT / "docker" / "pypgx"
SCRIPT = PYPGX / "pypgx_bundle.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(*args, cwd=None):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture()
def upstream(tmp_path):
    """A bundle repository with two commits, tag 0.28.0 on the first."""
    repo = tmp_path / "upstream"
    repo.mkdir()
    _git("init", "-q", str(repo))
    _git("commit", "-q", "--allow-empty", "-m", "pinned", cwd=repo)
    pinned = _git("rev-parse", "HEAD", cwd=repo)
    _git("tag", "-a", "0.28.0", "-m", "0.28.0", cwd=repo)
    _git("commit", "-q", "--allow-empty", "-m", "later", cwd=repo)
    later = _git("rev-parse", "HEAD", cwd=repo)
    return repo, pinned, later


def _run(bundle, tag, commit, url):
    return subprocess.run(
        ["bash", str(SCRIPT), str(bundle), tag, commit, url],
        env=GIT_ENV,
        capture_output=True,
        text=True,
    )


def _head(path):
    return _git("-C", str(path), "rev-parse", "HEAD")


def test_a_bundle_at_the_pinned_commit_is_used_as_it_is(upstream, tmp_path):
    repo, pinned, _ = upstream
    bundle = tmp_path / "pypgx-bundle"
    _git(
        "clone",
        "-q",
        "--branch",
        "0.28.0",
        "--depth",
        "1",
        f"file://{repo}",
        str(bundle),
    )
    marker = bundle / "kept"
    marker.write_text("x")

    result = _run(bundle, "0.28.0", pinned, "file:///nonexistent")

    assert result.returncode == 0, result.stderr
    assert marker.exists()
    assert _head(bundle) == pinned


def test_a_missing_bundle_is_cloned_and_checked(upstream, tmp_path):
    repo, pinned, _ = upstream
    bundle = tmp_path / "pypgx-bundle"

    result = _run(bundle, "0.28.0", pinned, f"file://{repo}")

    assert result.returncode == 0, result.stderr
    assert _head(bundle) == pinned


def test_a_bundle_at_another_commit_is_replaced_by_the_pinned_one(upstream, tmp_path):
    repo, pinned, later = upstream
    bundle = tmp_path / "pypgx-bundle"
    _git("clone", "-q", f"file://{repo}", str(bundle))
    assert _head(bundle) == later

    result = _run(bundle, "0.28.0", pinned, f"file://{repo}")

    assert result.returncode == 0, result.stderr
    assert _head(bundle) == pinned


def test_a_moved_tag_is_refused_and_the_bundle_left_alone(upstream, tmp_path):
    repo, pinned, later = upstream
    bundle = tmp_path / "pypgx-bundle"
    _git("clone", "-q", f"file://{repo}", str(bundle))
    _git("tag", "-f", "-a", "0.28.0", "-m", "moved", later, cwd=repo)
    other_pin = "0" * 40

    result = _run(bundle, "0.28.0", other_pin, f"file://{repo}")

    assert result.returncode == 1
    assert "refusing to start" in result.stderr
    assert _head(bundle) == later
    assert not (tmp_path / "pypgx-bundle.new").exists()


def test_a_clone_that_fails_is_refused(tmp_path):
    bundle = tmp_path / "pypgx-bundle"

    result = _run(bundle, "0.28.0", "0" * 40, f"file://{tmp_path}/absent")

    assert result.returncode == 1
    assert "refusing to start" in result.stderr
    assert not bundle.exists()


def test_no_pin_is_refused(upstream, tmp_path):
    repo, _, _ = upstream

    result = _run(tmp_path / "pypgx-bundle", "0.28.0", "", f"file://{repo}")

    assert result.returncode == 1
    assert "PYPGX_BUNDLE_COMMIT is empty" in result.stderr


# The image wires it: the pin the build checked is the one the start reads.


def test_setup_clones_nothing_itself_and_checks_through_the_pin():
    setup = (PYPGX / "setup_pypgx.sh").read_text(encoding="utf-8")
    assert "git clone" not in setup
    assert re.search(
        r"bash /app/pypgx_bundle\.sh /root/pypgx-bundle \S+ "
        r'"\$\{PYPGX_BUNDLE_COMMIT:-\}"[^\n]*\\\n[^\n]*\|\| exit 1',
        setup,
    ), setup


def test_the_image_carries_the_build_pin_into_the_container():
    dockerfile = (PYPGX / "Dockerfile.pypgx").read_text(encoding="utf-8")
    arg = dockerfile.index("ARG PYPGX_BUNDLE_COMMIT=")
    env = dockerfile.index("ENV PYPGX_BUNDLE_COMMIT=${PYPGX_BUNDLE_COMMIT}")
    assert arg < env
    assert re.search(
        r"COPY [^\n]*docker/pypgx/pypgx_bundle\.sh[^\n]* /app/", dockerfile
    )
