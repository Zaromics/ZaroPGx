"""Rows read back from the database hold the calls as PharmCAT wrote them; what is
served from them withholds what the report withheld.

An export of a job with no saved report data, and the PharmCAT API, served CYP2D6
"*1/*4" and its advice for a run whose report called neither.
"""

from __future__ import annotations

import json

import pytest

from app.api.models import JobCreate
from app.pharmcat.pharmcat_parser import PharmCATParser
from app.reports import stored_data
from app.services.fhir_export_service import FHIRExportService
from app.services.job_service import JobService
from app.services.pharmcat_data_service import PharmCATDataService
from tests.test_actionable_findings import _annotation, _diplotype, _report

RUN_ID = "database-gates"


@pytest.fixture
def job(db_session, tmp_path, monkeypatch, request):
    """A job on a PharmCAT run whose CYP2D6 is PyPGx's, measured without copy number,
    and whose CYP2C19 is short of its AMP/CAP set."""
    calls = {
        "CYP2D6": _diplotype("CYP2D6", "*1/*4", ["Intermediate Metabolizer"], "1.0"),
        "CYP2C19": _diplotype("CYP2C19", "*1/*1", ["Normal Metabolizer"]),
    }
    report = _report(
        RUN_ID,
        calls,
        {
            "codeine": _annotation(
                "Avoid codeine use.", "A", {"CYP2D6": "1.0"}, "CYP2D6", calls=calls
            )
        },
    )
    report["genes"]["CYP2D6"]["callSource"] = "OUTSIDE"
    report["genes"]["CYP2C19"]["uncalledHaplotypes"] = ["*2", "*3", "*17"]
    report["genes"]["CYP2C19"]["messages"] = [
        {
            "rule_name": "CYP2C19 *17 check for *4B",
            "exception_type": "ambiguity",
            "matches": {"gene": "CYP2C19"},
            "message": "Warning! Haplotype matches *17; *4 cannot be ruled out.",
        },
        {
            "rule_name": "CYP2C19 *3 missing",
            "exception_type": "ambiguity",
            "matches": {"gene": "CYP2C19"},
            "message": "CYP2C19 *3 missing: further testing may be warranted.",
        },
    ]
    PharmCATParser(db_session).parse_and_load(report, run_id=RUN_ID)

    jobs = JobService(db_session)
    created = jobs.create_job(JobCreate(workflow_type="genomic_analysis", name="db"))
    jobs.link_pharmcat_run(str(created.id), RUN_ID)
    metadata = dict(created.job_metadata or {})
    metadata["report_cyp2d6_without_copy_number"] = getattr(request, "param", False)
    created.job_metadata = metadata
    db_session.commit()

    out = tmp_path / "patient" / str(created.id)
    out.mkdir(parents=True)
    pypgx = {"success": True, "diplotype": "*1/*4", "details": {}}
    (out / "pypgx_result.json").write_text(
        json.dumps({"results": {"CYP2D6": pypgx}}), encoding="utf-8"
    )
    monkeypatch.setattr(stored_data, "REPORT_DIR", tmp_path)
    return str(created.id)


def _rows(data):
    return {row["gene"]: row for row in data["genes"]}


def test_the_workflow_data_withholds_what_the_report_would(db_session, job):
    data = PharmCATDataService(db_session).get_pharmcat_data_for_workflow(job)
    rows = _rows(data)
    assert rows["CYP2D6"]["diplotype"] == "" and rows["CYP2D6"]["allele1"] == ""
    assert rows["CYP2C19"]["diplotype"] == ""
    assert data["actionable_findings"] == []
    (drug,) = data["drugRecommendations"]
    assert "verdict withheld" in drug["recommendations"][0]["withheld_note"]


def test_the_report_reads_the_rows_as_stored(db_session, job):
    """It applies the gates itself, to these rows and PyPGx's."""
    service = PharmCATDataService(db_session, gated=False)
    rows = _rows(service.get_pharmcat_data_for_workflow(job))
    assert rows["CYP2D6"]["diplotype"] == "*1/*4"


def test_the_actionable_findings_and_the_export_withhold_too(db_session, job):
    assert PharmCATParser(db_session).get_actionable_findings(RUN_ID) == []
    result = FHIRExportService(db_session).export_pgx_report(run_id=RUN_ID)
    assert result["success"], result
    assert "*1/*4" not in result["content"] and '"*4"' not in result["content"]
    assert "No genotype is reported" in result["content"]


@pytest.mark.parametrize("job", [True], indirect=True)
def test_the_runs_override_keeps_cyp2d6_and_says_so(db_session, job):
    data = PharmCATDataService(db_session).get_pharmcat_data_for_workflow(job)
    row = _rows(data)["CYP2D6"]
    assert row["diplotype"] == "*1/*4"
    assert "without copy number" in row["copy_number_override"]["fhir_note"]


def test_the_api_routes_that_read_the_parser_withhold_too(client, db_session, job):
    """/diplotypes served CYP2C19's and CYP2D6's calls, /messages and the summary
    PharmCAT's notes naming them."""
    diplotypes = client.get(f"/api/pharmcat/diplotypes/{RUN_ID}").json()
    for row in diplotypes:
        assert row["gene_symbol"] in {"CYP2D6", "CYP2C19"}
        assert row["diplotype_label"] is None and row["allele1_name"] is None
        assert row["phenotype"] is None and row["activity_score"] is None
    assert diplotypes
    data = client.get(f"/api/pharmcat/workflow/{job}/data").json()
    (drug,) = data["drugRecommendations"]
    rec = drug["recommendations"][0]
    assert not rec.get("conditions") and "implications" not in rec
    for path in (f"messages/{RUN_ID}", f"summary/{RUN_ID}"):
        body = client.get(f"/api/pharmcat/{path}").text
        assert "Haplotype matches" not in body and "further testing" in body
