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


def test_the_sites_differ_between_the_genes_and_leave_out_1457(exon9):
    assert all(own != other for _, own, other in exon9.SITES)
    assert 42126611 not in {position for position, _, _ in exon9.SITES}
