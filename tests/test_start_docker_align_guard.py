"""start-docker stops while ZAROPGX_ALIGN_REFERENCE points inside reference/.

0.4.7's default for it was ./reference/pypgx, and an .env could name it outright. The
genome downloader moves that folder's files to reference/GRCh38/align and leaves links,
and mounted over /reference/GRCh38/align the folder then shows only links that point
nowhere: FASTQ refused, and the index built again.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(tmp_path, value):
    text = (ROOT / "start-docker.sh").read_text(encoding="utf-8")
    name = "require_align_reference_outside_the_tree"
    fn = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M).group(0)
    env = (
        ""
        if value is None
        else f"ZAROPGX_ALIGN_REFERENCE={value.format(here=tmp_path)}\n"
    )
    (tmp_path / ".env").write_text(env)
    return subprocess.run(
        ["bash", "-c", fn + f"{name}\necho went-on\n"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        "/mnt/big/zaropgx-align",
        "./reference/GRCh38/align",
        "{here}/reference/GRCh38/align/",
    ],
)
def test_unset_outside_or_the_new_place_goes_on(tmp_path, value):
    done = _run(tmp_path, value)
    assert done.returncode == 0 and "went-on" in done.stdout, done.stdout + done.stderr


@pytest.mark.parametrize(
    "value", ["./reference/pypgx", "reference/pypgx", "{here}/reference/pypgx"]
)
def test_a_folder_inside_the_tree_stops(tmp_path, value):
    done = _run(tmp_path, value)
    assert done.returncode == 1 and "went-on" not in done.stdout
    assert "Remove the line" in done.stdout


def test_both_scripts_check_before_they_stop_the_stack():
    bash = (ROOT / "start-docker.sh").read_text(encoding="utf-8")
    assert bash.index("\nrequire_align_reference_outside_the_tree\n") < bash.index(
        "\nif ! docker compose down"
    )
    ps1 = (ROOT / "start-docker.ps1").read_text(encoding="utf-8")
    assert ps1.index("if (-not (Test-AlignReferenceOutsideTheTree))") < ps1.index(
        'Invoke-Docker "docker compose down --remove-orphans"'
    )
