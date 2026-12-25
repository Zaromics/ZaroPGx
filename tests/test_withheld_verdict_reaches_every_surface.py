"""A withheld verdict must be withheld on every surface, whichever gate withheld it.

The Tier 1 gate marks a row ``tier1_withheld``; the CYP2D6 copy-number gate marks it
``cyp2d6_withheld``. The Executive Summary (which prefers PharmCAT's calls-only TSV,
EXECSUM_USE_TSV=true by default) and the exported genotype Observation read only the
first, so these tests run over every withholding mark.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.reports import cyp2d6_copy_number_gate, generator, tier1_gate, withheld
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


@pytest.mark.parametrize("mark", sorted(WITHHELD))
def test_the_report_says_once_that_pharmcats_files_still_show_the_call(mark):
    """PharmCAT's HTML, JSON and TSV are delivered beside the report as it wrote
    them, so they print what a gate emptied."""
    other = "tier1_withheld" if mark == "cyp2d6_withheld" else "cyp2d6_withheld"
    rows = [WITHHELD[mark](), WITHHELD[other]()]
    alert = withheld.pharmcat_files_alert(rows)
    assert alert.count("<p>") == 1
    assert "HTML, JSON and TSV" in alert


def _withheld_gene(gene, mark="tier1_withheld"):
    return {"gene": gene, "diplotype": "", mark: {"reason": "x"}}


def test_the_alert_names_the_gene_and_says_not_to_rely_on_the_files_for_it():
    alert = withheld.pharmcat_files_alert([_withheld_by_copy_number()])
    assert "still show the withheld call for CYP2D6.</strong>" in alert
    assert "drug advice included; do not rely on them for CYP2D6.</p>" in alert
    assert "calls for" not in alert


def test_the_alert_names_every_withheld_gene_once_and_in_order():
    rows = [
        _withheld_gene("DPYD"),
        _cyp2d6_row(),  # called: not named
        _withheld_by_copy_number(),
        _withheld_gene("CYP2C9"),
        _withheld_gene("CYP2C9", "cyp2d6_withheld"),  # twice: named once
    ]
    alert = withheld.pharmcat_files_alert(rows)
    assert (
        "still show the withheld calls for CYP2C9, CYP2D6 and DPYD.</strong>" in alert
    )
    assert "do not rely on them for CYP2C9, CYP2D6 and DPYD.</p>" in alert


def test_a_gene_name_is_escaped_in_the_alert():
    alert = withheld.pharmcat_files_alert([_withheld_gene("A<B")])
    assert "A&lt;B" in alert and "A<B" not in alert


def test_a_report_that_withholds_nothing_says_nothing_about_them():
    assert withheld.pharmcat_files_alert([_cyp2d6_row()]) is None
    assert withheld.pharmcat_files_alert(None) is None


def test_the_generated_page_carries_it_beside_the_gate(monkeypatch, tmp_path):
    """Through generate_report: the alert is appended where the gates run."""
    for key in generator.REPORT_CONFIG:
        if key.startswith(("write_", "show_pharmcat_")):
            monkeypatch.setitem(generator.REPORT_CONFIG, key, key == "write_html")
    data = {
        "genes": [_cyp2d6_row()],
        "drugRecommendations": [],
        "pypgx_results": {
            "results": {"CYP2D6": {"success": True, "diplotype": "*1/*1"}}
        },
    }
    generator.generate_report({"data": data}, str(tmp_path), {"id": "p1"}, job_id=None)
    (written,) = tmp_path.rglob("*_pgx_report.html")
    page = written.read_text(encoding="utf-8")
    assert "CYP2D6 was not called" in page
    assert page.count("own files still show the withheld call for CYP2D6") == 1
