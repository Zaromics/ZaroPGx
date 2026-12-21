"""start-docker stops while .env still holds HAPI FHIR at another version.

Before 0.4.8 HAPI_FHIR_TAG in .env kept HAPI where it was (UPGRADING.md said so for
0.4.6 and 0.4.7). compose.yml names HAPI's image now and nothing reads the setting, so
an install pinned to 8.x would move to 9.0 on its next start, and HAPI updates its
schema on first start, one way.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _function(name: str) -> str:
    text = (ROOT / "start-docker.sh").read_text(encoding="utf-8")
    found = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M)
    assert found, f"{name} is not in start-docker.sh"
    return found.group(0)


def _run(tmp_path, env_text):
    (tmp_path / ".env").write_text(env_text)
    shutil.copy(ROOT / "compose.yml", tmp_path / "compose.yml")
    script = (
        _function("require_hapi_not_held_back")
        + "require_hapi_not_held_back\necho went-on\n"
    )
    return subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True
    )


def _compose_hapi():
    return re.search(
        r"image: hapiproject/hapi:(\S+)", (ROOT / "compose.yml").read_text()
    ).group(1)


@pytest.mark.parametrize("env_text", ["DB_USER=u\n", "HAPI_FHIR_TAG=\n", None])
def test_no_pin_or_the_same_one_goes_on(tmp_path, env_text):
    text = (
        env_text if env_text is not None else f'HAPI_FHIR_TAG="{_compose_hapi()}"\r\n'
    )
    done = _run(tmp_path, text)
    assert done.returncode == 0 and "went-on" in done.stdout, done.stdout + done.stderr


def test_an_older_pin_stops_before_anything_restarts(tmp_path):
    done = _run(tmp_path, "HAPI_FHIR_TAG=v8.10.0-2\n")
    assert done.returncode == 1 and "went-on" not in done.stdout
    assert "v8.10.0-2" in done.stdout and _compose_hapi() in done.stdout
    assert "compose.override.yml" in done.stdout


def test_both_scripts_check_before_they_stop_the_stack():
    bash = (ROOT / "start-docker.sh").read_text(encoding="utf-8")
    assert bash.index("\nrequire_hapi_not_held_back\n") < bash.index(
        "if ! docker compose down"
    )
    ps1 = (ROOT / "start-docker.ps1").read_text(encoding="utf-8")
    assert "function Test-HapiNotHeldBack" in ps1
    assert ps1.index("if (-not (Test-HapiNotHeldBack))") < ps1.index(
        'Invoke-Docker "docker compose down --remove-orphans"'
    )
