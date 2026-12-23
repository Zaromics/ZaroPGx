"""A withheld verdict must be withheld on every surface, whichever gate withheld it.

The Tier 1 gate marks a row ``tier1_withheld``; the CYP2D6 copy-number gate marks it
``cyp2d6_withheld``. The Executive Summary (which prefers PharmCAT's calls-only TSV,
EXECSUM_USE_TSV=true by default) and the exported genotype Observation read only the
first, so these tests run over every withholding mark.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.reports import cyp2d6_copy_number_gate, tier1_gate
from app.reports.generator import summary_rows
from app.services.fhir_export_service import FHIRExportService


def _cyp2d6_row():
    """A CYP2D6 row as the report builds it: PyPGx's call, taken by PharmCAT."""
    return {
        "gene": "CYP2D6",
        "diplotype": "*1/*1",
        "diplotype_display": "*1/*1",
        "phenotype": "Normal Metabolizer",
        "activity_score": "2.0",
        "call_source": "OUTSIDE",
        "tool_source": "PyPGx",
    }


def _withheld_by_copy_number():
    row = _cyp2d6_row()
    assert cyp2d6_copy_number_gate.withhold_cyp2d6_without_copy_number(
        [row], ["CYP2D6"]
    )
    return row


def _withheld_by_tier1():
    row = _cyp2d6_row()
    rows = [row]
    assert tier1_gate.withhold_inadequate_calls(
        rows,
        {
            "genes": {
                "CYP2D6": {
                    "uncalledHaplotypes": ["*3", "*4", "*5", "*6"],
                    "sourceDiplotypes": [
                        {"allele1": {"name": "*1"}, "allele2": {"name": "*1"}}
                    ],
                }
            }
        },
    )
    return row


WITHHELD = {
    "cyp2d6_withheld": _withheld_by_copy_number,
    "tier1_withheld": _withheld_by_tier1,
}


@pytest.mark.parametrize("mark", sorted(WITHHELD))
def test_the_executive_summary_does_not_restore_the_call_from_the_tsv(mark):
    """The summary is built from PharmCAT's TSV, which still carries the call."""
    row = WITHHELD[mark]()
    assert row.get(mark), "the gate did not mark the row"
    tsv = [
        {
            "gene": "CYP2D6",
            "diplotype_display": "*1/*1",
            "phenotype": "Normal Metabolizer",
            "activity_score": "2.0",
        }
    ]

    shown = [r for r in summary_rows(tsv, [row]) if r.get("gene") == "CYP2D6"][0]

    assert not shown.get("diplotype"), shown
    assert shown.get("called") is False, shown


@pytest.mark.parametrize("mark", sorted(WITHHELD))
def test_the_exported_genotype_says_why_it_has_none(mark):
    """ "Unknown" alone reads as a gene a tool tested and could not call."""
    row = WITHHELD[mark]()

    observation = FHIRExportService(MagicMock())._create_genotype_observation(
        row, "urn:uuid:p", "run-1"
    )

    notes = " ".join(note.get("text", "") for note in observation.get("note") or [])
    assert notes.strip(), f"{mark}: the bundle gives no reason"
    assert "CYP2D6" in notes or "this gene" in notes or "this run" in notes


def test_every_withholding_mark_is_covered_here():
    """A third gate must not quietly skip these surfaces: this fails until its mark
    is added above, with the tests then saying whether its readers exist."""
    import re
    from pathlib import Path

    reports = Path(__file__).resolve().parents[1] / "app" / "reports"
    found = set()
    for path in reports.rglob("*.py"):
        found |= set(
            re.findall(
                r"""row\[["']([a-z0-9_]*withheld)["']\]\s*=""",
                path.read_text(encoding="utf-8", errors="replace"),
            )
        )

    assert found <= set(
        WITHHELD
    ), f"withholding marks with no surface tests: {found - set(WITHHELD)}"
