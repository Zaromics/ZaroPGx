"""Every package an image installs with pip is pinned to one version.

The science stacks were pinned first, because a floating PyPGx or pyomo changes
calls. The web stacks floated, and four images built weeks apart held four FastAPI
releases. A rebuild should install what was tested, so every name a Dockerfile hands
to pip carries ``==``. A requirements file (``-r``) is someone else's pin list, and a
``git+`` URL is pinned by its tag, so both are left alone. FastAPI's behavior comes
from Starlette and pydantic underneath it, so an install naming fastapi pins those
too. Nothing installs at container start: the image is the install.
"""

import re
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILES = sorted(
    [ROOT / "Dockerfile", *ROOT.glob("docker/**/Dockerfile*")],
    key=lambda p: str(p),
)
# pip options that take a value; the value is not a package.
VALUED = {"-r", "--requirement", "-c", "--constraint", "-i", "--index-url", "--python"}


def _instructions(path):
    """Each RUN instruction, continuation lines joined, comments dropped."""
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [line[4:] for line in joined.splitlines() if line.startswith("RUN ")]


def _pip_installs(command):
    """The argument lists of every `pip install` in a shell command."""
    for part in re.split(r"&&|;|\|\|", command):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        for i in range(len(words) - 1):
            if words[i] in ("pip", "pip3") and words[i + 1] == "install":
                yield words[i + 2 :]


def _packages(args):
    skip = False
    for word in args:
        if skip:
            skip = False
            continue
        if word in VALUED:
            skip = True
            continue
        if word.startswith("-") or word.startswith("git+"):
            continue
        yield word


def _installs():
    found = []
    for path in DOCKERFILES:
        for command in _instructions(path):
            for args in _pip_installs(command):
                if "--upgrade" in args and list(_packages(args)) == ["pip"]:
                    continue  # upgrading pip itself before the real install
                found.append((path.relative_to(ROOT), list(_packages(args))))
    return found


def test_the_scan_finds_the_service_installs():
    images = {str(path) for path, packages in _installs() if packages}
    for expected in (
        "docker/gatk-api/Dockerfile.gatk-api",
        "docker/genome-downloader/Dockerfile.downloader",
        "docker/mtdna-server-2/Dockerfile",
        "docker/nextflow/Dockerfile.nextflow",
        "docker/pharmcat/Dockerfile",
        "docker/pypgx/Dockerfile.pypgx",
        "docker/zarohla/Dockerfile",
    ):
        assert expected in images


def test_every_package_an_image_installs_is_pinned():
    floating = [
        f"{path}: {package}"
        for path, packages in _installs()
        for package in packages
        if "==" not in package
    ]
    assert floating == []


def test_an_install_naming_fastapi_pins_starlette_and_pydantic():
    missing = []
    for path, packages in _installs():
        names = {re.split(r"[\[=]", package)[0].lower() for package in packages}
        if "fastapi" in names:
            missing += [
                f"{path}: {dep}"
                for dep in ("starlette", "pydantic")
                if dep not in names
            ]
    assert missing == []


def test_no_service_installs_packages_when_it_starts():
    installing = [
        str(path.relative_to(ROOT))
        for path in sorted(ROOT.glob("docker/**/*.sh"))
        if re.search(r"\bpip3? install\b", path.read_text(encoding="utf-8"))
    ]
    assert installing == []
