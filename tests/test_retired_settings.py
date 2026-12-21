"""An .env made before 0.4.8 may still set a version; it does nothing, and the app says so."""

from app.utils import retired_settings


def test_a_stale_version_line_is_named():
    env = {"ZAROPGX_TAG": "0.4.7", "PHARMCAT_VERSION": "3.4.0", "LOG_LEVEL": "INFO"}
    assert retired_settings.retired_in_use(env) == ["ZAROPGX_TAG", "PHARMCAT_VERSION"]
    message = retired_settings.warning(["ZAROPGX_TAG", "PHARMCAT_VERSION"])
    assert "ZAROPGX_TAG, PHARMCAT_VERSION in .env no longer do anything" in message


def test_an_empty_line_is_not_named():
    """The templates carried HAPI_FHIR_VERSION= and ZAROPGX_VERSION= empty."""
    env = {"HAPI_FHIR_VERSION": "", "ZAROPGX_VERSION": "  "}
    assert retired_settings.retired_in_use(env) == []


def test_one_line_reads_in_the_singular():
    assert retired_settings.warning(["HAPI_FHIR_TAG"]).startswith(
        "HAPI_FHIR_TAG in .env no longer does anything"
    )


def test_no_reported_version_reads_them():
    """A report or page states the versions that ran, never a value from .env."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[1]
    reads = re.compile(r"""(getenv|environ\.get|environ\[)\(?\s*["'](\w+)["']""")
    for path in (root / "app").rglob("*.py"):
        if path.name == "retired_settings.py":
            continue
        for _, name in reads.findall(path.read_text(encoding="utf-8")):
            assert name not in retired_settings.RETIRED_VERSION_SETTINGS, (path, name)
