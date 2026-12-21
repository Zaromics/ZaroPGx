"""The versions compose.yml writes out, read once for the tests that compare against them.

Every version in compose.yml is a literal (no ``${NAME:-default}``), so the checkout
decides what runs. These read it the way compose does: from the image lines and the
PharmCAT build argument.
"""

import re
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "compose.yml"


def _text() -> str:
    return COMPOSE.read_text(encoding="utf-8")


def release_tag() -> str:
    """The tag every zaromicsresearch/zaropgx-* image carries (one tag for all)."""
    tags = set(re.findall(r"image:\s*zaromicsresearch/zaropgx-[a-z-]+:(\S+)", _text()))
    assert len(tags) == 1, f"compose.yml names more than one release tag: {tags}"
    return tags.pop()


def pharmcat_version() -> str:
    """The PharmCAT release: the pharmcat build argument and every service's value."""
    found = set(re.findall(r"PHARMCAT_VERSION[:=]\s*([0-9][0-9.]*)\b", _text()))
    assert len(found) == 1, f"compose.yml names more than one PharmCAT: {found}"
    return found.pop()


def hapi_tag() -> str:
    found = re.search(r"image:\s*hapiproject/hapi:(\S+)", _text())
    assert found, "compose.yml no longer names the HAPI FHIR image"
    return found.group(1)
