"""The ReportLab PDF, the report's fallback when WeasyPrint fails, prints the report.

It printed every template_data key not on a seven-key list as a heading and bullets:
the whole report HTML as "Template Html: ...", the workflow PNG as a base64 text dump,
the report id a second time. It drew "Analysis Workflow" twice -- once always, and
again with a fixed five-step list ("VCF", "PharmCAT", "Comprehensive report
generation") whenever it found no SVG text, which with Kroki's PNG diagrams was always.
Asked for "the ReportLab fallback", generate_report went through a factory whose order
put WeasyPrint first, so the failed engine ran again; and a failed PDF left a .txt
beside the HTML saying "Report content would be here."
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

from reportlab.platypus import Image, Paragraph

import app.reports.generator as generator_module
import app.reports.pdf_generators as pdf_generators

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "test_data"


def _png_uri():
    from PIL import Image as PILImage

    buf = io.BytesIO()
    PILImage.new("RGB", (400, 200), "white").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _story(monkeypatch, tmp_path, template_data):
    """The flowables ReportLabGenerator builds, and whether it wrote the PDF."""
    seen = []
    real = pdf_generators.SimpleDocTemplate

    class Recording(real):
        def build(self, story, *args, **kwargs):
            seen.extend(story)
            return super().build(story, *args, **kwargs)

    monkeypatch.setattr(pdf_generators, "SimpleDocTemplate", Recording)
    out = tmp_path / "r.pdf"
    ok = pdf_generators.ReportLabGenerator().generate_pdf(template_data, str(out))
    texts = [f.getPlainText() for f in seen if isinstance(f, Paragraph)]
    images = [f for f in seen if isinstance(f, Image)]
    return ok and out.exists(), texts, images


def _template_data(png=""):
    return {
        "sample_identifier": "S1",
        "report_id": "r1",
        "template_html": "<html><body>the whole report</body></html>",
        "job_workflow_diagram": {"png_data_uri": png, "html": "", "pdf_style": ""},
        "credits": {"tools": ["PharmCAT"]},
        "diplotypes": [{"gene": "CYP2C19", "diplotype": "*1/*2"}],
    }


def test_no_internal_key_is_printed(monkeypatch, tmp_path):
    written, texts, _ = _story(monkeypatch, tmp_path, _template_data(_png_uri()))
    assert written
    joined = "\n".join(texts)
    assert "Template Html" not in joined
    assert "the whole report" not in joined
    assert "base64" not in joined
    assert "Job Workflow Diagram" not in joined
    assert "Credits:" not in joined


def test_the_workflow_is_the_runs_diagram_drawn_once(monkeypatch, tmp_path):
    written, texts, images = _story(monkeypatch, tmp_path, _template_data(_png_uri()))
    assert written
    assert texts.count("Analysis Workflow") == 1
    assert len(images) == 1
    assert not any("Comprehensive report generation" in t for t in texts)


def test_no_diagram_is_no_workflow_section(monkeypatch, tmp_path):
    written, texts, images = _story(monkeypatch, tmp_path, _template_data())
    assert written
    assert "Analysis Workflow" not in texts
    assert images == []
    assert not any(t.startswith("Workflow:") for t in texts)


def test_a_diagram_that_will_not_decode_is_left_out(monkeypatch, tmp_path):
    bad = "data:image/png;base64,bm90IGEgcG5n"
    written, texts, images = _story(monkeypatch, tmp_path, _template_data(bad))
    assert written
    assert "Analysis Workflow" not in texts and images == []


def _report(monkeypatch, tmp_path, weasyprint_fails, reportlab_writes):
    """generate_report on PharmCAT's example with WeasyPrint failing; records which
    PDF engines were asked."""
    for key in list(generator_module.REPORT_CONFIG):
        if key.startswith(("write_", "show_")):
            monkeypatch.setitem(
                generator_module.REPORT_CONFIG,
                key,
                key in ("write_html", "write_pdf"),
            )
    monkeypatch.setattr(generator_module, "PDF_ENGINE", "weasyprint")
    monkeypatch.setattr(generator_module, "PDF_FALLBACK", True)
    called = []

    def weasyprint(html_content, output_path):
        called.append("WeasyPrint")
        if weasyprint_fails:
            raise RuntimeError("no fonts")
        Path(output_path).write_bytes(b"%PDF-1.4\n")

    def reportlab(self, template_data, output_path, workflow_diagram=None):
        called.append("ReportLab")
        if reportlab_writes:
            Path(output_path).write_bytes(b"%PDF-1.4\n")
        return reportlab_writes

    monkeypatch.setattr(generator_module, "generate_pdf_from_html", weasyprint)
    monkeypatch.setattr(pdf_generators.ReportLabGenerator, "generate_pdf", reportlab)
    monkeypatch.setattr(pdf_generators.WeasyPrintGenerator, "generate_pdf", weasyprint)
    data = json.loads((DATA / "pharmcat.example.report.json").read_text())
    result = generator_module.generate_report(
        {"data": data}, str(tmp_path), {"id": "p1"}, job_id=None
    )
    return result, called


def test_the_reportlab_fallback_is_reportlab(monkeypatch, tmp_path):
    result, called = _report(monkeypatch, tmp_path, True, True)
    assert called == ["WeasyPrint", "ReportLab"]
    assert result.get("pdf_path")


def test_a_pdf_neither_engine_wrote_leaves_no_placeholder(monkeypatch, tmp_path):
    result, called = _report(monkeypatch, tmp_path, True, False)
    assert called == ["WeasyPrint", "ReportLab"]
    assert not result.get("pdf_path")
    assert list(tmp_path.rglob("*.txt")) == [
        p for p in tmp_path.rglob("*.txt") if p.name.endswith(".header.txt")
    ]
    assert not any(
        "Report content would be here" in p.read_text(errors="replace")
        for p in tmp_path.rglob("*.txt")
    )


def test_an_uncalled_gene_has_no_empty_phenotype():
    line = pdf_generators._diplotype_line(
        {"gene": "ABCB1", "diplotype": "", "phenotype": "", "call_source": "NONE"}
    )
    assert "Phenotype" not in line
    assert line.startswith("<b>ABCB1:</b> [")
    called = pdf_generators._diplotype_line(
        {
            "gene": "CYP2C19",
            "diplotype": "*1/*2",
            "phenotype": "Intermediate Metabolizer",
        }
    )
    assert "*1/*2 (Phenotype: Intermediate Metabolizer)" in called


def test_it_prints_the_alerts_and_what_advice_rests_on(monkeypatch, tmp_path):
    """It printed "Avoid codeine use" bare for a withheld CYP2D6, no alert, and failed
    outright on a link in PharmCAT's own text."""
    data = _template_data()
    data["workflow_warnings"] = [
        "<p>&#9888; <strong>CYP2D6 was not called: its copy number could not be "
        "measured.</strong> From small variants alone the genotype was *1/*4.</p>"
    ]
    data["diplotypes"] = [
        {"gene": "CYP2D6", "diplotype": "", "no_call_note": "Copy number not assessed."}
    ]
    data["recommendations"] = [
        {
            "drug": "codeine",
            "recommendation": 'Avoid codeine use. <a href="https://x.org" rel="y">'
            "See here</a><ul><li>Item</li></ul>",
            "tier1_no_call": ["CYP2D6"],
            "tier1_no_call_reason": "its copy number could not be measured",
        },
        {
            "drug": "amitriptyline",
            "recommendation": "Use half the dose.",
            "partly_withheld": ["CYP2D6"],
            "partly_withheld_reason": "its copy number could not be measured",
        },
    ]
    written, texts, _ = _story(monkeypatch, tmp_path, data)
    assert written
    joined = "\n".join(texts)
    assert "CYP2D6 was not called: its copy number could not be measured." in joined
    assert "Copy number not assessed." in joined
    assert "No genotype under this guidance. CYP2D6 had its verdict withheld" in joined
    assert "Part of this guidance has no genotype under it." in joined
    assert "See here (https://x.org)" in joined and "<" not in joined
