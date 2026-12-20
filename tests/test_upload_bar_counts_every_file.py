"""The upload bar's finished total is every file sent, not the first one.

The form takes a BAM or CRAM with its index in one pick, in either order (the
server handles an index chosen first). completeUpload read files[0].size, so a BAM
with its .bai finished on the BAM's size alone, and an index picked first finished
on the index's few megabytes after a multi-gigabyte upload.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "app/static/js/GenomeDownloadProgress.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def _complete_upload(sizes):
    source = JS.read_text(encoding="utf-8")
    body = re.search(
        r"\n    completeUpload\(\) \{\n(.*?)\n    \}\n", source, re.S
    ).group(1)
    script = f"""
const files = {json.dumps([{"size": s} for s in sizes])};
globalThis.document = {{ getElementById: id => id === 'genomicFile' ? {{ files }} : null }};
const calls = [];
const self = {{
  updateProgress: (...a) => calls.push(a),
  showStatus: () => {{}},
}};
(function () {{ {body} }}).call(self);
process.stdout.write(JSON.stringify(calls[calls.length - 1]));
"""
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_one_file_finishes_on_its_size():
    assert _complete_upload([5_000]) == [100, 5_000, 5_000]


@pytest.mark.parametrize(
    "sizes", [[40_000_000_000, 9_000_000], [9_000_000, 40_000_000_000]]
)
def test_an_alignment_and_its_index_finish_on_both(sizes):
    assert _complete_upload(sizes) == [100, sum(sizes), sum(sizes)]
