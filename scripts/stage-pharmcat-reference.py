#!/usr/bin/env python3
"""Stage PharmCAT's GRCh38 under reference/, where config/references.json puts it.

The genome downloader does this on a normal install. The E2E stack runs no downloads
(compose.e2e.yml), so scripts/e2e-up.sh and CI call this instead: from the manifest's
pinned source, checked against its SHA-256 before it is unpacked. Does nothing when the
files are already there.
"""

import hashlib
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.utils import reference_layout as layout  # noqa: E402


def main() -> int:
    fasta = layout.path("pharmcat_grch38", ROOT / "reference")
    if all(p.exists() for p in [fasta, *layout.companions("pharmcat_grch38", ROOT / "reference")]):
        print(f"{fasta} is staged")
        return 0
    url, pin = layout.source_url("pharmcat_grch38"), layout.sha256("pharmcat_grch38")
    fasta.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tar = Path(tmp) / "reference.tar"
        for attempt in range(1, 6):
            try:
                print(f"Fetching {url} (attempt {attempt})")
                urllib.request.urlretrieve(url, tar)
                break
            except OSError as exc:
                print(f"  {exc}")
                time.sleep(30 * attempt)
        else:
            return 1
        digest = hashlib.sha256()
        with open(tar, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != pin:
            print(f"{url}: SHA-256 {digest.hexdigest()}, pinned {pin}; discarded")
            return 1
        subprocess.run(["tar", "-xf", str(tar), "-C", str(fasta.parent)], check=True)
    print(f"Staged {fasta}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
