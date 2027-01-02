"""The pinned SHA-256s of UCSC's liftover chains, and a cached check of them.

genome-downloader stages the chain on the shared /reference and checks it against
its pin when it downloads it; the pins are config/references.json's. gatk-api's
/liftover-vcf and the mtDNA service read the chain from that mount, where anything
could have replaced it since, so they check it again before they use it.
Dockerfile.gatk-api and the mtDNA Dockerfile copy this file in, with the manifest.

Hashing the 225 KB file takes about a millisecond; the result is still cached by
the file's identity (device, inode, size, mtime, ctime), so a request does not
re-read an unchanged file.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from typing import Dict, Optional, Tuple

# reference_layout sits in /job-client in an image and beside this file in the
# checkout; this file is copied into images on its own, so it imports no `app`.
try:
    import reference_layout  # pyright: ignore[reportMissingImports]
except ModuleNotFoundError:
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import reference_layout  # pyright: ignore[reportMissingImports]

# 225,277 bytes, Last-Modified 2026-12-16: where it comes from is in the manifest.
CHAIN_SHA256 = reference_layout.sha256("hg19_to_hg38_chain")

# UCSC's hg38ToHg19.over.chain.gz, 1,246,411 bytes. The REVERSE direction, and it is
# never applied to sample data: it exists only so PharmCAT's GRCh38-only position list
# can be expressed in GRCh37 coordinates, which is what lets a GRCh37 gVCF be genotyped
# at positions it actually contains (gatk-api's derive_grch37_positions).
REVERSE_CHAIN_SHA256 = reference_layout.sha256("hg38_to_hg19_chain")

# PharmCAT's position list, per release. gatk-api's /gvcf-to-vcf reads it from the
# shared /reference, as genome-downloader stages it.
PHARMCAT_POSITIONS_SHA256 = reference_layout.pins_by_pharmcat("pharmcat_positions")

_verified: Dict[Tuple[str, str], Tuple[int, int, int, int, int]] = {}
_lock = threading.Lock()


def pinned_mismatch(path: str, expected: str, what: str) -> Optional[str]:
    """None when the file at `path` matches `expected`; otherwise the reason, to
    refuse with. Cached per file identity: device, inode, size, mtime and ctime, so
    a copy that keeps the mtime (cp -p, rsync -a) is still checked again."""
    key = (path, expected)
    try:
        with open(path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            seen = (
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            )
            with _lock:
                if _verified.get(key) == seen:
                    return None
            digest = hashlib.sha256()
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as e:
        # Unlinked since the caller saw it (genome-downloader's startup check removes
        # one that fails), or unreadable: refused like a mismatch, not a 500.
        with _lock:
            _verified.pop(key, None)
        return (
            f"{what} at {path} could not be read ({e.strerror or e}); restart "
            "genome-downloader, which checks it at startup and fetches a good copy "
            "(its /status says whether it did)."
        )
    actual = digest.hexdigest()
    if actual != expected:
        with _lock:
            _verified.pop(key, None)
        return (
            f"{what} at {path} does not match its pinned SHA-256 (expected "
            f"{expected}, got {actual}). Restarting genome-downloader is enough: its "
            "startup check removes the file and fetches a good copy (its /status "
            "says whether it did)."
        )
    with _lock:
        _verified[key] = seen
    return None


def chain_mismatch(path: str, expected: str = CHAIN_SHA256) -> Optional[str]:
    """pinned_mismatch() for the liftover chain. The caller checks that the file
    exists first."""
    return pinned_mismatch(path, expected, "The liftover chain")
