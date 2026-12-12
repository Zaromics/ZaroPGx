"""E2E for a genotype export: a zipped MyHeritage download, through the whole stack.

The array lane (0.4.3, #236) was validated at its endpoint, in its Nextflow process run
verbatim and in the compiled DAG, but never run whole: "what is still unexercised is a
full pipeline execution, which needs the whole stack". This runs it whole, from the
archive a vendor actually hands out -- unpacked, typed `array`, read onto PharmCAT's
positions by gatk-api, genotyped by PharmCAT, gated, reported.

The rows are real PharmCAT positions with made-up genotypes, the kind of handful a chip
carries: single-position genes with CPIC guidance (VKORC1, IFNL3, ABCG2) and two of
CYP2C19's positions. The report must say where its genotypes came from: the vendor, read
from the file's banner inside the zip, is named in the delivered report.

The conversion reads PharmCAT's position list from the reference tree, which the genome
downloader stages; a stack that has not staged it yet fails the step saying so, and
that is reported here as a skip with its reason rather than as a pipeline failure.
"""

import io
import time
import zipfile

import pytest

from tests.e2e.report_links import assert_report_links_resolve

TERMINAL_OK = {"completed"}
TERMINAL_BAD = {"failed", "cancelled", "error"}

ROWS = [
    ("rs9923231", "CT"),  # VKORC1 -1639G>A, C/T on GRCh38
    ("rs12979860", "CC"),  # IFNL3
    ("rs2231142", "GT"),  # ABCG2 Q141K
    ("rs6025", "CC"),  # F5
    ("rs12248560", "CC"),  # CYP2C19*17 position
    ("rs4244285", "GA"),  # CYP2C19*2 position
]
MYHERITAGE = (
    "# MyHeritage DNA raw data.\n"
    "RSID,CHROMOSOME,POSITION,RESULT\n"
    + "".join(f'"{rsid}","1","1","{gt}"\n' for rsid, gt in ROWS)
)


def _zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("MyHeritage_raw_dna_data.csv", MYHERITAGE)
    return buffer.getvalue()


@pytest.mark.e2e
def test_a_zipped_myheritage_download_completes_with_a_report(e2e_client):
    files = {"files": ("MyHeritage_raw_dna_data.zip", _zip(), "application/zip")}
    data = {
        "sample_identifier": "e2e-myheritage",
        "reference_genome": "hg38",
        "optitype_enabled": "false",
        "gatk_enabled": "true",
        "pypgx_enabled": "true",
        "report_enabled": "true",
    }
    resp = e2e_client.post(
        "/upload/genomic-data", files=files, data=data, timeout=120.0
    )
    assert resp.status_code in {200, 201}, resp.text
    body = resp.json()
    assert body.get("file_type") == "array", body
    options = body["workflow"]["options"]
    assert options["needs_array_conversion"] is True
    assert options["needs_pypgx"] is False
    job_id = body.get("job_id")
    assert job_id, body

    deadline = time.time() + 45 * 60
    status = None
    job = {}
    while time.time() < deadline:
        wr = e2e_client.get(f"/api/v1/jobs/{job_id}")
        assert wr.status_code == 200, wr.text
        job = wr.json()
        status = (job.get("status") or "").lower()
        if status in TERMINAL_OK | TERMINAL_BAD:
            break
        time.sleep(10)

    if status in TERMINAL_BAD:
        # The failed step's own words (job_service keeps a sidecar's FAILED message
        # as the step's error, #292).
        progress = e2e_client.get(f"/api/v1/jobs/{job_id}/progress")
        said = str(progress.json().get("error") or "") if progress.is_success else ""
        if "position list is not staged" in said:
            pytest.skip(
                "PharmCAT's position list is not staged in this stack's reference "
                "tree yet; the array lane cannot run without it"
            )
    assert status in TERMINAL_OK, f"job ended as {status}: {job}"

    reports_resp = e2e_client.get(f"/reports/job/{job_id}")
    assert reports_resp.status_code == 200, reports_resp.text
    payload = reports_resp.json()
    assert payload.get("status") == "completed", payload
    reports = payload.get("reports")
    assert isinstance(reports, dict) and reports, f"no reports: {payload}"
    assert_report_links_resolve(e2e_client, reports)
    assert reports.get("pdf_path"), reports

    page = e2e_client.get(reports["interactive_html_path"])
    assert page.status_code == 200, page.text[:500]
    assert "This MyHeritage export" in page.text, "the report does not name the vendor"
