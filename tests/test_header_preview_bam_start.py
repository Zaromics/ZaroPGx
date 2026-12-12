"""A BAM's start, sent without the rest, still has a readable header.

The header preview sends only a file's first megabytes. Every such start lacks
the BGZF EOF marker a whole BAM ends with, and pysam refuses a BAM without one
unless told to ignore truncation, so the preview read no BAM's header at all:
it asked for a longer start, then a longer one, up to the whole file.
"""

from __future__ import annotations

from pathlib import Path

import pysam

from app.api.utils.header_inspector import header_cut_short, inspect_header

DATA = Path(__file__).resolve().parents[1] / "test_data"


def _big_bam(path: Path) -> None:
    """A BAM many BGZF blocks long, with the fixture's header and its reads repeated."""
    with pysam.AlignmentFile(str(DATA / "pgx_ngs_example.bam"), "rb") as src:
        reads = list(src.fetch(until_eof=True))
        with pysam.AlignmentFile(str(path), "wb", header=src.header) as out:
            for _ in range(1500):
                for read in reads:
                    out.write(read)


def test_a_bam_start_reads_its_header(tmp_path):
    whole = tmp_path / "whole.bam"
    _big_bam(whole)
    data = whole.read_bytes()
    assert len(data) > 2 * 65536, "fixture too small to cut"
    start = tmp_path / "start.bam"
    start.write_bytes(data[:65536])

    full = inspect_header(str(whole))
    cut = inspect_header(str(start))

    assert "error" not in cut, cut.get("error")
    assert cut["file_info"]["format"] == "BAM"
    assert cut["sequences"] == full["sequences"]
    assert cut["metadata"]["reference_genome"] == full["metadata"]["reference_genome"]
    assert header_cut_short(str(start), cut) is False


def test_a_bam_cut_inside_its_header_asks_for_more(tmp_path):
    whole = tmp_path / "whole.bam"
    _big_bam(whole)
    start = tmp_path / "start.bam"
    start.write_bytes(whole.read_bytes()[:2048])
    assert header_cut_short(str(start), inspect_header(str(start))) is True
