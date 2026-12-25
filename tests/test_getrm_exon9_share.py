"""The arithmetic in scripts/getrm/exon9_share.py: what a CYP2D6 call predicts at exon 9.

The reads need the GeT-RM cuts, which are not in the repository, so what is pinned here
is how a diplotype becomes a number of copies and when a measured share rules one out.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "getrm" / "exon9_share.py"


@pytest.fixture(scope="module")
def exon9():
    spec = importlib.util.spec_from_file_location("getrm_exon9_share", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "diplotype, share",
    [
        ("*1/*2", 2 / 4),
        ("*4/*5", 1 / 3),  # the deletion adds no copy
        ("*2x2/*10", 3 / 5),
        ("*1/*36x2+*10", 2 / 6),
        ("*3/(*68)+*4", 2 / 5),  # bracketed tandem member: a copy
        ("*2 (*35)/*9", 2 / 4),  # bracketed alternative: not another copy
        ("*36 + *10/*36 + *10", 2 / 6),
    ],
)
def test_the_share_a_call_predicts(exon9, diplotype, share):
    assert exon9.expected_share(diplotype) == pytest.approx(share)


@pytest.mark.parametrize("text", ["", None, "Unknown", "*1", "*1/?", "*1/*2/*3"])
def test_a_call_it_cannot_read_predicts_nothing(exon9, text):
    assert exon9.expected_share(text) is None
    assert exon9.fits(exon9.expected_share(text), 0.0, 1.0) == "unreadable"


def test_na18565s_reads_rule_out_our_call_and_not_getrms(exon9):
    low, high = exon9.interval(36, 176)
    assert exon9.fits(exon9.expected_share("*10/*36x2"), low, high) == "yes"
    assert exon9.fits(exon9.expected_share("*10/*36 + *10"), low, high) == "NO"


def test_na18545s_two_arrangements_hold_the_same_copies(exon9):
    """The count cannot decide this one, and must not appear to."""
    assert exon9.expected_share("*5/*36x2+*10x2") == exon9.expected_share(
        "*36 + *10/*36 + *10"
    )


def test_a_right_call_two_standard_errors_out_is_not_ruled_out(exon9):
    """NA18861: 35 of 80 against a third. 31 genomes at 95% give one or two of these."""
    low, high = exon9.interval(35, 80)
    assert exon9.fits(exon9.expected_share("*5/*29"), low, high) == "yes"


def test_a_fragment_is_typed_only_when_its_bases_agree(exon9):
    assert exon9.read_type(14, 0) == "CYP2D6"
    assert exon9.read_type(1, 13) == "CYP2D7"
    assert exon9.read_type(7, 7) == "ambiguous"
    assert exon9.read_type(4, 0) is None


def _cut(path, exon9, contig, reads):
    """A coordinate-sorted, indexed BAM holding `reads`, each (name, gene locus, type,
    flag, base quality, sites): `type` is whose bases it carries at the 14 sites,
    "own" for CYP2D6's or "other" for CYP2D7's, or a pair of them split between the
    two. Every other base is A."""
    pysam = pytest.importorskip("pysam")
    start = min(position for position, _, _ in exon9.SITES) - 1
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": contig, "LN": 5e7}],
    }
    made = []
    for name, shift, kind, flag, quality in reads:
        bases = ["A"] * 100
        for number, (position, own, other) in enumerate(exon9.SITES):
            wanted = kind if kind in ("own", "other") else kind[number % 2]
            bases[position - 1 - start] = own if wanted == "own" else other
        made.append((start + shift, name, "".join(bases), flag, quality))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for begin, name, sequence, flag, quality in sorted(made):
            read = pysam.AlignedSegment(out.header)
            read.query_name, read.flag, read.reference_id = name, flag, 0
            read.reference_start, read.mapping_quality = begin, 60
            read.cigartuples = [(0, len(sequence))]
            read.query_sequence = sequence
            read.query_qualities = pysam.qualitystring_to_array(
                chr(33 + quality) * len(sequence)
            )
            out.write(read)
    pysam.index(str(path))
    return path


def _reads(exon9):
    d7 = exon9.TO_CYP2D7
    return [
        ("a", 0, "own", 0, 30),  # a CYP2D6 exon 9, at CYP2D6
        ("b", d7, "own", 0, 30),  # the same, aligned to CYP2D7: a hybrid's reads do
        ("c", 0, "own", 0, 30),  # one fragment of two reads is counted once
        ("c", d7, "own", 0, 30),
        ("d", 0, "other", 0, 30),  # a CYP2D7 exon 9, at CYP2D6
        ("e", d7, "other", 0, 30),
        ("f", 0, ("own", "other"), 0, 30),  # half and half: typed ambiguous
        ("g", 0, "other", 1024, 30),  # a duplicate is not a fragment
        ("h", 0, "other", 0, 10),  # bases below Q15 are not read, so too few sites
    ]


def test_the_reads_are_counted_by_fragment_and_by_the_gene_whose_bases_they_carry(
    exon9, tmp_path
):
    cram = _cut(tmp_path / "s.bam", exon9, "chr22", _reads(exon9))
    assert exon9.count(cram) == {"CYP2D6": 3, "CYP2D7": 2, "ambiguous": 1}


def test_an_alignment_that_names_the_contig_22_is_counted_too(exon9, tmp_path):
    """GRCh38's coordinates are the same under Ensembl's names; it used to raise
    "invalid contig" and stop the whole table."""
    cram = _cut(tmp_path / "s.bam", exon9, "22", _reads(exon9))
    assert exon9.count(cram) == {"CYP2D6": 3, "CYP2D7": 2, "ambiguous": 1}


def test_an_alignment_without_chr22_says_so_and_does_not_stop_the_table(
    exon9, tmp_path, monkeypatch, capsys
):
    pysam = pytest.importorskip("pysam")
    bam = _cut(tmp_path / "s.bam", exon9, "chr1", [])
    with pytest.raises(ValueError, match="no chr22"):
        exon9.count(bam)

    # main() goes on to the next sample, and names this one
    calls = tmp_path / "calls.tsv"
    calls.write_text(
        "sample\tgene\trole\tgetrm\tzaropgx\n"
        "S1\tCYP2D6\treport\t*1/*2\t*1/*2\n"
        "S2\tCYP2D6\treport\t*1/*2\t*1/*2\n"
    )
    cuts = tmp_path / "cuts"
    cuts.mkdir()
    (cuts / "S1.pgx.cram").write_bytes(bam.read_bytes())
    (cuts / "S1.pgx.cram.bai").write_bytes((tmp_path / "s.bam.bai").read_bytes())
    monkeypatch.setattr("sys.argv", ["exon9_share.py", str(calls), str(cuts)])
    assert pysam  # imported above
    exon9.main()
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith("S1\tno chr22") for line in out)
    assert any(line.startswith("S2\tno cut") for line in out)


def test_the_sites_differ_between_the_genes_and_leave_out_1457(exon9):
    assert all(own != other for _, own, other in exon9.SITES)
    assert 42126611 not in {position for position, _, _ in exon9.SITES}
