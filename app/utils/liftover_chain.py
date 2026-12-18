"""The pinned SHA-256s of UCSC's liftover chains, and a cached check of them.

genome-downloader stages the chain on the shared /reference and checks it against
this pin when it downloads it (docker/genome-downloader/downloader_api.py carries
the same value, since its image builds from its own directory; a test keeps the
two equal). gatk-api's /liftover-vcf and the mtDNA service read the chain from that
mount, where anything could have replaced it since, so they check it again before
they use it. Dockerfile.gatk-api and the mtDNA Dockerfile copy this file in.

Hashing the 227 KB file takes about a millisecond; the result is still cached by
the file's identity (device, inode, size, mtime, ctime), so a request does not
re-read an unchanged file.
"""

from __future__ import annotations

import hashlib
import os
import threading
from typing import Dict, Optional, Tuple

# 227,698 bytes, unchanged since 2014: see the hg19_to_hg38_chain entry in
# docker/genome-downloader/downloader_api.py for where it comes from.
CHAIN_SHA256 = "5c0598e500ceb5a78c73086929e8ef993aec309bcafb595139b53d440b125a1d"

# UCSC's hg38ToHg19.over.chain.gz, 1,246,411 bytes. The REVERSE direction, and it is
# never applied to sample data: it exists only so PharmCAT's GRCh38-only position list
# can be expressed in GRCh37 coordinates, which is what lets a GRCh37 gVCF be genotyped
# at positions it actually contains (gatk-api's derive_grch37_positions). Same provenance
# treatment as the chain above -- see the hg38_to_hg19_chain entry in
# docker/genome-downloader/downloader_api.py.
REVERSE_CHAIN_SHA256 = (
    "14a712e8e147d9fc8e9d87d51977b46f6f8ddb93efbe5d0843d86b6205f587b1"
)

# PharmCAT's position list, per release, as genome-downloader pins it
# (PHARMCAT_SHA256 in its downloader_api.py; a test keeps the two equal). gatk-api's
# /gvcf-to-vcf reads it from the same shared /reference.
PHARMCAT_POSITIONS_SHA256 = {
    "3.4.0": "63f49b9004b6a5ca921deebe8ec59f8e45f6990543e07b7890c0d6201f5e69fc",
    "3.5.1": "4f2d3a65986dc34cf1cd420ae534e9ec48f88979dbb713e7ed2bb96e47ff0fd3",
}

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
