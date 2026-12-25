"""A CYP2D6 or CYP2A6 call says that nothing confirmed it.

ZaroPGx has one caller for each of these genes, PyPGx: PharmCAT takes CYP2D6 from it as
an outside call and does not call CYP2A6 at all. Every other gene PharmCAT calls on an
alignment run is read by both callers and compared (app/reports/caller_agreement.py).
These two were printed as flatly as the rest. On the GeT-RM genomes they are where the
structural errors are: both of PyPGx's structural CYP2D6 misses had the total copy
number right, in one the copies split between the chromosomes wrongly and in the other
an allele wrong (the second *36 read as *10), which is why the alert says "the allele
assigned to a copy, or the arrangement of copies" (scripts/getrm/caller-augmentation.md).

Stated as a clinical report states a limitation: a short flag beside the call, and the
limitation once under Alerts and Warnings, as information. Where copy number was not
measured the copy-number note already says what the call cannot show, so the
structural-variant sentence is left to the genes whose copy number was measured.
"""

from __future__ import annotations

import json
import re
from html import unescape
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app.reports.generator as generator_module
from app.reports.single_caller import CALL_NOTE, GENES, alert, annotate_genes
from tests.report_marks import marks_as_characters

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "test_data"


def _pypgx_outside(gene, diplotype):
    """A PharmCAT row whose call PyPGx supplied as an outside call (CYP2D6)."""
    return {
        "gene": gene,
        "diplotype": diplotype,
        "call_source": "OUTSIDE",
        "tool_source": "PyPGx",
    }


def _pypgx_only(gene, diplotype):
    """A gene PharmCAT never saw, as the generator adds PyPGx's calls (CYP2A6)."""
    return {"gene": gene, "diplotype": diplotype, "tool_source": "PyPGx"}


def _clean(fragment):
    fragment = marks_as_characters(fragment)
    return unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip())


def test_the_two_genes_are_cyp2d6_and_cyp2a6():
    assert set(GENES) == {"CYP2D6", "CYP2A6"}


def test_the_flag_beside_the_call_is_short():
    row = _pypgx_outside("CYP2D6", "*1/*36+*10")
    assert annotate_genes([row]) == {"CYP2D6": True}
    assert row["single_caller"]["call_note"] == CALL_NOTE
    assert (
        CALL_NOTE == "Single caller (PyPGx); not independently confirmed (see Alerts)"
    )


def test_the_alert_states_the_limitation_once_for_both_genes():
    rows = [_pypgx_outside("CYP2D6", "*1/*4"), _pypgx_only("CYP2A6", "*1/*4")]
    entry = alert(annotate_genes(rows))
    assert entry["tone"] == "info"
    text = _clean(entry["html"])
    assert text.startswith("ℹ️ Not independently confirmed: PyPGx is the only caller")
    assert (
        "for CYP2D6 and CYP2A6, so the calls have not been confirmed by a second "
        "caller or an orthogonal method." in text
    )
    assert "CYP2D6/CYP2D7 hybrid alleles" in text
    assert "CYP2A6/CYP2A7 hybrid alleles" in text
    # Both ways a call can be wrong at the right copy number, measured on CYP2D6 only.
    assert text.count("allele assigned to a copy") == 1
    assert text.count("arrangement of copies") == 1


def test_without_copy_number_the_structural_sentence_is_left_out():
    """The copy-number note and alert already say what a call without read depth
    cannot show; the structural-variant sentence would say it twice."""
    row = _pypgx_outside("CYP2D6", "*1/*4")
    row["copy_number_not_assessed"] = {"call_note": "Copy number not assessed"}
    found = annotate_genes([row])
    assert found == {"CYP2D6": False}
    text = _clean(alert(found)["html"])
    assert "the call has not been confirmed" in text
    assert "hybrid" not in text
    assert "hybrid" not in row["single_caller"]["fhir_note"]


def test_no_flagged_call_is_no_alert():
    assert alert({}) is None
    assert alert(annotate_genes([_pypgx_outside("CYP2D6", "Unknown/Unknown")])) is None


@pytest.mark.parametrize(
    "row",
    [
        _pypgx_outside("CYP2D6", "Unknown/Unknown"),
        _pypgx_outside("CYP2D6", ""),
        # A gene a second caller reads, or one PyPGx is not the source of.
        {"gene": "CYP2C19", "diplotype": "*1/*2", "call_source": "MATCHER"},
        _pypgx_only("CYP1A2", "*1A/*1F"),
        # An outside call whose tool the run did not record (Call letter X).
        {"gene": "CYP2D6", "diplotype": "*1/*4", "call_source": "OUTSIDE"},
        "not a row",
    ],
)
def test_nothing_else_gets_the_note(row):
    annotate_genes([row])
    assert not (isinstance(row, dict) and row.get("single_caller"))


def test_the_flag_sits_beside_the_call_without_a_warning_mark():
    from app.reports.generator import env

    row = _pypgx_outside("CYP2D6", "*1/*4")
    annotate_genes([row])
    note = str(env.get_template("_pypgx_evidence.html").module.call_notes(row))
    assert 'class="call-note single-caller-note"' in note
    assert _clean(note) == CALL_NOTE
    assert "⚠️" not in _clean(note)


def test_the_fhir_genotype_carries_the_limitation_in_full():
    from app.services.fhir_export_service import FHIRExportService

    row = dict(_pypgx_outside("CYP2D6", "*1/*4"), phenotype="Intermediate Metabolizer")
    annotate_genes([row])
    obs = FHIRExportService(MagicMock())._create_genotype_observation(
        gene_data=row, patient_ref="Patient/p", run_id="r"
    )
    note = row["single_caller"]["fhir_note"]
    assert {"text": note} in obs["note"]
    assert note.startswith("Not independently confirmed. PyPGx is the only caller")
    assert "allele assigned to a copy" in note
    assert "arrangement of copies" in note


def _report(monkeypatch, tmp_path, pypgx):
    for key in list(generator_module.REPORT_CONFIG):
        if key.startswith(("write_", "show_")):
            monkeypatch.setitem(
                generator_module.REPORT_CONFIG, key, key == "write_html"
            )
    data = json.loads((DATA / "pharmcat.example.report.json").read_text())
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "pypgx_result.json").write_text(json.dumps(pypgx), encoding="utf-8")
    monkeypatch.setattr(generator_module, "load_job_file_type", lambda *a, **k: "bam")
    result = generator_module.generate_report(
        {"data": data}, str(tmp_path), {"id": "p1"}, job_id=None
    )
    return result, (tmp_path / result["html_path"].split("/")[-1]).read_text()


def test_the_report_flags_a_cyp2a6_call_and_says_why_once(monkeypatch, tmp_path):
    pypgx = {
        "success": True,
        "results": {
            "CYP2A6": {
                "success": True,
                "gene": "CYP2A6",
                "diplotype": "*1/*4",
                "details": {"phenotype_method": None, "copy_number": "Normal"},
            }
        },
    }
    result, page = _report(monkeypatch, tmp_path / "a6", pypgx)
    rows = {r["gene"]: r for r in result["processed_data"]["genes"]}
    assert rows["CYP2A6"]["single_caller"]["call_note"] == CALL_NOTE
    body = _clean(page.split("</style>")[-1])
    assert CALL_NOTE in body
    assert body.count("Not independently confirmed:") == 1
    assert "CYP2A6/CYP2A7 hybrid alleles" in body
    # PharmCAT example's CYP2D6 is an outside call with no tool recorded (X).
    assert "single_caller" not in rows["CYP2D6"]
    assert not any(r.get("single_caller") for g, r in rows.items() if g not in GENES)
