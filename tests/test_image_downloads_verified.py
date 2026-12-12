"""Everything an image downloads is checked before it is used.

TLS proves who served a file, not that it is the file that was tested: a release
asset can be replaced and a tag can be moved. So every download in a Dockerfile is
checked in the same RUN step against a value written in the repo: a release asset
by the SHA-256 GitHub publishes for it, a signing key by its fingerprint, a git
checkout by its commit. htslib's suite is held to the same rule by
tests/test_htslib_suite_pins.py.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILES = sorted(
    [ROOT / "Dockerfile", *ROOT.glob("docker/**/Dockerfile*")],
    key=lambda p: str(p),
)
DOWNLOAD = re.compile(r"\b(?:wget|curl)\b[^&|;]*?https?://(?!localhost)")
CHECK = re.compile(r"sha256sum -c|gpg --show-keys")


def _runs(path):
    """Each RUN instruction, continuation lines joined, comments dropped."""
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [line[4:] for line in joined.splitlines() if line.startswith("RUN ")]


def test_the_scan_sees_the_downloads():
    downloading = {
        str(path.relative_to(ROOT))
        for path in DOCKERFILES
        for run in _runs(path)
        if DOWNLOAD.search(run)
    }
    for expected in (
        "Dockerfile",
        "docker/gatk-api/Dockerfile.gatk-api",
        "docker/nextflow/Dockerfile.nextflow",
        "docker/pharmcat/Dockerfile",
    ):
        assert expected in downloading


def test_every_download_is_checked_in_its_own_step():
    unchecked = [
        f"{path.relative_to(ROOT)}: {run[:90]}"
        for path in DOCKERFILES
        for run in _runs(path)
        if len(DOWNLOAD.findall(run)) > len(CHECK.findall(run))
    ]
    assert unchecked == []


def test_every_git_checkout_is_checked_by_commit():
    unchecked = [
        f"{path.relative_to(ROOT)}: {run[:90]}"
        for path in DOCKERFILES
        for run in _runs(path)
        if "git clone" in run and not re.search(r"rev-parse HEAD", run)
    ]
    assert unchecked == []


def test_the_pypgx_bundle_is_the_release_pypgx_is_pinned_to():
    dockerfile = (ROOT / "docker/pypgx/Dockerfile.pypgx").read_text(encoding="utf-8")
    pinned = re.search(r"\bpypgx==(\S+)", dockerfile).group(1)
    cloned = re.findall(r"git clone --branch (\S+) [^\n]*pypgx-bundle", dockerfile)
    assert cloned == [pinned]


def test_every_pip_install_from_git_names_a_commit():
    by_tag = [
        f"{path.relative_to(ROOT)}: {url}"
        for path in DOCKERFILES
        for run in _runs(path)
        for url in re.findall(r"git\+\S+", run)
        if not re.search(r"@[0-9a-f]{40}$", url)
    ]
    assert by_tag == []
