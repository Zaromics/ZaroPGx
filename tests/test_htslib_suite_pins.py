"""The three places that build htslib, bcftools and samtools build the same release,
and check each tarball against the same SHA-256.

docker/common/build-htslib-suite.sh builds them for gatk-api, pypgx and zarohla; the
app's Dockerfile and pharmcat's build them in place. A version moved in one and not
the others would leave two services reading the same file with different htslibs,
and a hash that differs between them means one of them was copied wrong.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docker" / "common" / "build-htslib-suite.sh"
IN_PLACE = {
    "app": ROOT / "Dockerfile",
    "pharmcat": ROOT / "docker" / "pharmcat" / "Dockerfile",
}
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _script_pins() -> tuple[str, dict[str, str]]:
    text = SCRIPT.read_text(encoding="utf-8")
    default = re.search(r'VERSION="\$\{HTSLIB_SUITE_VERSION:-([0-9.]+)\}"', text)
    version = default.group(1)
    hashes = {
        tool: digest
        for tool, pinned, digest in re.findall(
            r"^\s*(\w+)-([0-9.]+)\) echo ([0-9a-f]+) ;;", text, re.M
        )
        if pinned == version
    }
    return version, hashes


def _dockerfile_pins(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    text = path.read_text(encoding="utf-8")
    versions = dict(
        re.findall(r"^ENV (HTSLIB|BCFTOOLS|SAMTOOLS)_VERSION=(\S+)$", text, re.M)
    )
    hashes = dict(
        re.findall(r"^ARG (HTSLIB|BCFTOOLS|SAMTOOLS)_SHA256=(\S+)$", text, re.M)
    )
    return versions, hashes


def test_the_script_pins_a_hash_for_every_tool_at_its_version():
    version, hashes = _script_pins()
    assert set(hashes) == {"htslib", "bcftools", "samtools"}, (version, hashes)
    for tool, digest in hashes.items():
        assert SHA256.match(digest), (tool, digest)


def test_the_script_checks_each_tarball_before_unpacking_it():
    text = SCRIPT.read_text(encoding="utf-8")
    check = text.index("sha256sum -c -")
    assert text.index("wget -q") < check < text.index("tar -xjf")


def test_in_place_builds_match_the_script():
    version, script_hashes = _script_pins()
    for image, path in IN_PLACE.items():
        versions, hashes = _dockerfile_pins(path)
        assert versions, f"{image}: no *_VERSION found in {path}"
        for tool, pinned in versions.items():
            assert (
                pinned == version
            ), f"{image} builds {tool.lower()} {pinned}, the script {version}"
            assert (
                hashes.get(tool) == script_hashes[tool.lower()]
            ), f"{image}: {tool.lower()} hash"


def test_in_place_builds_check_every_tarball_they_fetch():
    for image, path in IN_PLACE.items():
        text = path.read_text(encoding="utf-8")
        # The htslib suite's own tarballs; every other download is
        # test_image_downloads_verified.py's.
        suite = r"(HTSLIB|BCFTOOLS|SAMTOOLS)"
        fetched = set(
            re.findall(r"releases/download/\$\{" + suite + r"_VERSION\}", text)
        )
        checked = set(re.findall(r'echo "\$\{' + suite + r"_SHA256\}  ", text))
        assert fetched and fetched == checked, (image, fetched, checked)
