#!/usr/bin/env python3
"""
Environment-Configured Dual-Lane PDF Generation System

This module provides an abstracted interface for PDF generation with two backends:
- Primary engine: Configured via PDF_ENGINE environment variable (weasyprint or reportlab)
- Fallback engine: Automatically selected based on PDF_FALLBACK environment variable

Both backends implement the same interface, making them interchangeable.
The system respects environment configuration for engine priority and fallback behavior.
"""

# Standard library imports
import base64
import html
import io
import logging
import os
import re
import tempfile
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

# Third-party imports
from jinja2 import Environment, FileSystemLoader, Template, select_autoescape
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image,
    PageBreak,
    Paragraph,
    Preformatted,
    SimpleDocTemplate,
    Spacer,
)

# Optional import: see the note in app/reports/generator.py. WeasyPrint's native
# dependencies are container-only, and this module is reached from app.main via
# upload_router, so an unguarded import breaks every import of the app off-host.
try:
    from weasyprint import HTML
    from weasyprint.text.fonts import FontConfiguration

    _HAS_WEASYPRINT = True
except Exception as _weasyprint_import_error:  # optional dependency at runtime
    HTML = None  # type: ignore
    FontConfiguration = None  # type: ignore
    _HAS_WEASYPRINT = False
    logging.getLogger(__name__).warning(
        "WeasyPrint unavailable (%s); the WeasyPrint PDF generator will be skipped.",
        _weasyprint_import_error,
    )

# Local imports
from app.pharmcat.pharmcat_messages import paragraphs
from app.reports.credits import ref_numbers
from app.reports.generator import (
    activity_score_num,
    build_report_credits,
    get_disclaimer,
    get_license_name,
    get_license_url,
    get_source_url,
    register_report_template_helpers,
    report_branding_context,
)
from app.reports.marks import TYPED_MARKS
from app.reports.provenance import called_by_text
from app.reports.withheld import REASONS, sentence

logger = logging.getLogger(__name__)


def _plain(fragment: Any) -> str:
    """A report's or PharmCAT's HTML fragment as ReportLab paragraph markup: the text
    escaped, a link as its words and URL, breaks and list items as lines. ReportLab
    parses a Paragraph and fails the whole document on a tag or attribute it does not
    know, which PharmCAT's guidance has; its fonts cannot draw the marks."""
    text = re.sub(r"<li\b[^>]*>", "<br>", str(fragment or ""))
    lines = []
    for line in paragraphs(text):
        for mark in (*TYPED_MARKS, chr(0xFE0F)):
            line = line.replace(mark, "")
        if line.strip():
            lines.append(html.escape(line.strip()))
    return "<br/>".join(lines)


def _rests_on(rec: dict) -> str:
    """The card note of the templates, as paragraph markup, or ""."""
    for key, state in (
        ("tier1_no_call", "none"),
        ("chosen_with_withheld", "chosen"),
        ("partly_withheld", "part"),
    ):
        genes = rec.get(key)
        if genes:
            reason = rec.get(f"{key}_reason") or REASONS["tier1_withheld"]
            lead, rest = sentence(genes, reason, state, rec.get(f"{key}_tail", ""))
            return f"<b>{lead}</b> {html.escape(rest)}<br/>"
    return ""


def _diplotype_line(diplotype: dict) -> str:
    """One gene's flowing-text line for the ReportLab fallback report.

    This lane renders paragraphs, not a table, so it carries no legend and no
    hover text. It therefore states provenance in words -- a bare ``C``/``X``/
    ``?`` glyph would be uninterpretable here, and dropping provenance
    entirely (what this lane did before BACKLOG 28 + 216) left the fallback PDF
    silently less honest than the HTML report of the same run.
    """
    gene_name = diplotype.get("gene", "Unknown")
    diplotype_value = str(
        diplotype.get("diplotype_display") or diplotype.get("diplotype") or ""
    ).strip()
    phenotype = str(diplotype.get("phenotype") or "").strip()
    activity_score = diplotype.get("activity_score")

    text = f"<b>{gene_name}:</b>"
    if diplotype_value:
        text += f" {diplotype_value}"
    # An uncalled gene's phenotype is blank or a placeholder; "(Phenotype: )" said
    # nothing.
    if phenotype and phenotype.lower() not in ("unknown", "n/a", "none"):
        text += f" (Phenotype: {phenotype})"
    # `and activity_score` used to drop a score of 0 -- 0.0, Decimal("0.0000") and
    # "0" are all falsy or falsy-adjacent, and 0 is the Poor Metabolizer end of the
    # scale, i.e. the most clinically consequential value the field ever holds.
    # Presence is decided numerically (the same activity_score_num the HTML lanes
    # filter through, which also rejects "N/A"/"Unknown"/blank); the raw value is
    # still what gets printed, so stored precision is preserved.
    if activity_score_num(activity_score) is not None:
        text += f" (Activity Score: {activity_score})"
    text += f" [{called_by_text(diplotype)}]"
    if not diplotype_value and diplotype.get("no_call_note"):
        text += f"<br/>{html.escape(str(diplotype['no_call_note']))}"
    return text


def _workflow_png(template_data: Dict[str, Any], width: float):
    """The run's workflow diagram as a ReportLab Image scaled to ``width``, or None.

    generate_report puts the diagram's PNG data URI in template_data's
    ``job_workflow_diagram``; it is empty when Kroki could not draw one.
    """
    diagram = template_data.get("job_workflow_diagram") or {}
    uri = str(diagram.get("png_data_uri") or "")
    prefix = "data:image/png;base64,"
    if not uri.startswith(prefix):
        return None
    try:
        data = base64.b64decode(uri[len(prefix) :], validate=True)
        reader = ImageReader(io.BytesIO(data))
        w, h = reader.getSize()
    except Exception as e:
        logger.warning("Workflow diagram not drawn: %s", e)
        return None
    scale = min(1.0, width / float(w))
    return Image(io.BytesIO(data), width=w * scale, height=h * scale)


class PDFGenerator(ABC):
    """Abstract base class for PDF generators."""

    @abstractmethod
    def generate_pdf(
        self,
        template_data: Dict[str, Any],
        output_path: str,
        workflow_diagram: Optional[bytes] = None,
    ) -> bool:
        """
        Generate a PDF report.

        Args:
            template_data: Data to render in the template
            output_path: Path where PDF should be saved
            workflow_diagram: Optional PNG bytes for workflow diagram

        Returns:
            bool: True if successful, False otherwise
        """
        pass


class ReportLabGenerator(PDFGenerator):
    """ReportLab-based PDF generator."""

    def __init__(self):
        self.name = "ReportLab"

    def generate_pdf(
        self,
        template_data: Dict[str, Any],
        output_path: str,
        workflow_diagram: Optional[bytes] = None,
    ) -> bool:
        """Generate PDF using ReportLab."""
        try:
            logger.info(f"Using {self.name} for PDF generation")

            # Create PDF document
            doc = SimpleDocTemplate(
                output_path,
                pagesize=A4,
                rightMargin=18 * mm,
                leftMargin=18 * mm,
                topMargin=18 * mm,
                bottomMargin=18 * mm,
            )

            # Build story (content)
            story = []
            styles = getSampleStyleSheet()

            # Custom styles
            title_style = ParagraphStyle(
                "CustomTitle",
                parent=styles["Heading1"],
                fontSize=18,
                spaceAfter=12,
                alignment=TA_CENTER,
                textColor=colors.darkblue,
            )

            heading_style = ParagraphStyle(
                "CustomHeading",
                parent=styles["Heading2"],
                fontSize=14,
                spaceAfter=8,
                textColor=colors.darkblue,
            )

            normal_style = ParagraphStyle(
                "CustomNormal", parent=styles["Normal"], fontSize=11, spaceAfter=6
            )
            mono_style = ParagraphStyle(
                "Mono",
                parent=styles["Code"],
                fontName="Courier",
                fontSize=9.5,
                leading=11.5,
                spaceAfter=6,
            )

            # Compute display sample once and reuse
            # A sample's name, never the patient UUID (app.reports.generator.
            # display_sample_identifier); None when the run has none.
            display_sample = template_data.get(
                "display_sample_id"
            ) or template_data.get("sample_identifier")

            # Title
            title = (
                f"Pharmacogenomic Report - Sample {display_sample}"
                if display_sample
                else "Pharmacogenomic Report"
            )
            story.append(Paragraph(title, title_style))
            story.append(Spacer(1, 12))

            # Sample Information -- always, so a run with no sample name still
            # carries its Report ID.
            story.append(Paragraph("Sample Information", heading_style))
            story.append(
                Paragraph(
                    f"<b>Sample ID:</b> {display_sample or 'Not provided'}",
                    normal_style,
                )
            )
            if "report_id" in template_data:
                story.append(
                    Paragraph(
                        f"<b>Report ID:</b> {template_data['report_id']}",
                        normal_style,
                    )
                )
            if "file_type" in template_data:
                story.append(
                    Paragraph(
                        f"<b>File Type:</b> {template_data['file_type']}",
                        normal_style,
                    )
                )
            story.append(Spacer(1, 12))

            # Add timestamp if available
            current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            story.append(
                Paragraph(f"<b>Report Generated:</b> {current_time}", normal_style)
            )
            story.append(Spacer(1, 12))

            # Add workflow information if available
            if "workflow" in template_data and template_data["workflow"]:
                story.append(Paragraph("Workflow Information", heading_style))
                workflow = template_data["workflow"]
                if isinstance(workflow, dict):
                    if "file_type" in workflow:
                        story.append(
                            Paragraph(
                                f"<b>File Type:</b> {workflow['file_type']}",
                                normal_style,
                            )
                        )
                    if "used_gatk" in workflow:
                        story.append(
                            Paragraph(
                                f"<b>GATK Used:</b> {'Yes' if workflow['used_gatk'] else 'No'}",
                                normal_style,
                            )
                        )
                    if "used_pypgx" in workflow:
                        story.append(
                            Paragraph(
                                f"<b>PyPGx Used:</b> {'Yes' if workflow['used_pypgx'] else 'No'}",
                                normal_style,
                            )
                        )
                    if "used_pharmcat" in workflow:
                        story.append(
                            Paragraph(
                                f"<b>PharmCAT Used:</b> {'Yes' if workflow['used_pharmcat'] else 'No'}",
                                normal_style,
                            )
                        )
                story.append(Spacer(1, 12))

            # The run's workflow diagram (generator.job_workflow_diagram), as the
            # PNG the WeasyPrint report draws; no diagram, no section.
            workflow_png = _workflow_png(template_data, doc.width)
            if workflow_png is not None:
                story.append(Paragraph("Analysis Workflow", heading_style))
                story.append(Spacer(1, 6))
                story.append(workflow_png)
                story.append(Spacer(1, 12))

            # Analysis Results - Use the actual template data instead of just basic results
            if "analysis_results" in template_data:
                story.append(Paragraph("Analysis Results", heading_style))
                results = template_data["analysis_results"]
                if isinstance(results, dict):
                    for key, value in results.items():
                        if value:
                            story.append(
                                Paragraph(f"<b>{key}:</b> {value}", normal_style)
                            )
                story.append(Spacer(1, 12))

            # What the reader must know before the calls: the same alerts as the
            # page, without which a withheld or overridden call goes unexplained.
            warnings = template_data.get("workflow_warnings") or []
            if warnings:
                story.append(Paragraph("Alerts and Warnings", heading_style))
                for warning in warnings:
                    story.append(Paragraph(_plain(warning), normal_style))
                story.append(Spacer(1, 12))

            # Handle diplotypes data specifically
            if "diplotypes" in template_data and template_data["diplotypes"]:
                story.append(Paragraph("Gene Diplotypes", heading_style))
                story.append(Spacer(1, 6))

                diplotypes = template_data["diplotypes"]
                if isinstance(diplotypes, list):
                    for diplotype in diplotypes:
                        if isinstance(diplotype, dict):
                            # Handle different diplotype formats
                            if "gene" in diplotype:
                                story.append(
                                    Paragraph(_diplotype_line(diplotype), normal_style)
                                )
                                story.append(Spacer(1, 3))
                            elif "name" in diplotype:
                                # Alternative format (legacy support)
                                story.append(
                                    Paragraph(
                                        f"<b>{diplotype.get('name', 'Unknown')}:</b> {diplotype.get('value', 'Unknown')}",
                                        normal_style,
                                    )
                                )
                                story.append(Spacer(1, 3))
                            else:
                                # Generic format
                                story.append(
                                    Paragraph(f"• {str(diplotype)}", normal_style)
                                )
                                story.append(Spacer(1, 3))
                        else:
                            story.append(Paragraph(f"• {str(diplotype)}", normal_style))
                            story.append(Spacer(1, 3))
                story.append(Spacer(1, 12))

            # Handle recommendations data specifically
            if "recommendations" in template_data and template_data["recommendations"]:
                story.append(Paragraph("Drug Recommendations", heading_style))
                story.append(Spacer(1, 6))

                recommendations = template_data["recommendations"]
                if isinstance(recommendations, list):
                    for recommendation in recommendations:
                        if isinstance(recommendation, dict):
                            # Handle different recommendation formats
                            if "drug" in recommendation:
                                drug_name = recommendation.get("drug", "Unknown")
                                recommendation_text = recommendation.get(
                                    "recommendation", "See report for details"
                                )
                                guidelines = recommendation.get("guidelines", [])

                                rec_text = (
                                    f"<b>{html.escape(str(drug_name))}:</b> "
                                    f"{_rests_on(recommendation)}"
                                    f"{_plain(recommendation_text)}"
                                )
                                if guidelines:
                                    rec_text += (
                                        f" (Guidelines: {', '.join(guidelines)})"
                                    )

                                story.append(Paragraph(rec_text, normal_style))
                            else:
                                # Generic format
                                story.append(
                                    Paragraph(f"• {str(recommendation)}", normal_style)
                                )
                        else:
                            story.append(
                                Paragraph(f"• {str(recommendation)}", normal_style)
                            )
                story.append(Spacer(1, 12))

            # Genomic Datafile Header section (new page)
            try:
                header_text = template_data.get("header_text")
                if not header_text:
                    # Try to load from output directory using report_id or patient_id
                    patient_dir = Path(output_path).parent
                    report_id = str(template_data.get("report_id") or "").strip()
                    candidates = []
                    if report_id:
                        candidates.append(patient_dir / f"{report_id}.header.txt")
                    sample_identifier = str(
                        template_data.get("sample_identifier")
                        or template_data.get("patient_id")
                        or ""
                    ).strip()
                    if sample_identifier:
                        candidates.append(
                            patient_dir / f"{sample_identifier}.header.txt"
                        )
                    # Any *.header.txt fallback
                    for p in patient_dir.glob("*.header.txt"):
                        if p not in candidates:
                            candidates.append(p)
                    for cand in candidates:
                        if cand.exists():
                            header_text = cand.read_text(
                                encoding="utf-8", errors="ignore"
                            )
                            break
                if header_text:
                    story.append(PageBreak())
                    story.append(Paragraph("Genomic Datafile Header", heading_style))
                    story.append(
                        Paragraph(
                            "The submitted genomic datafile's header matter is reproduced below. Please note that if any conversion or re-alignment operations were performed, the header information below does not reflect that; the header from the original uploaded file is what is shown.",
                            normal_style,
                        )
                    )
                    story.append(Spacer(1, 6))
                    story.append(Preformatted(header_text, mono_style))
            except Exception as _hdr_e:
                logger.debug(f"Header text section skipped: {_hdr_e}")

            # Platform and Citations: the same credits as the WeasyPrint report
            # (app/reports/credits.py), as plain paragraphs. This lane had none:
            # no versions, no references, no license.
            try:
                credits = template_data.get("credits") or build_report_credits()
                story.append(Paragraph("Platform and Citations", heading_style))
                for kind, title in (
                    ("software", "Software"),
                    ("data", "Data and knowledge"),
                ):
                    story.append(Paragraph(f"<b>{title}</b>", normal_style))
                    for row in credits.get(kind, []):
                        refs = ref_numbers(row["refs"])
                        story.append(
                            Paragraph(
                                html.escape(
                                    f"{row['name']} {row['version']}: {row['used_for']}"
                                    + (f" [{refs}]" if refs else "")
                                ),
                                normal_style,
                            )
                        )
                story.append(Paragraph("<b>References</b>", normal_style))
                for ref in credits.get("references", []):
                    story.append(
                        Paragraph(
                            html.escape(f"{ref['n']}. {ref['text']}"), normal_style
                        )
                    )
                for notice in credits.get("notices", []):
                    story.append(Paragraph(html.escape(notice), normal_style))
                story.append(
                    Paragraph(
                        html.escape(
                            f"ZaroPGx is distributed under the {get_license_name()} "
                            f"({get_license_url()}). Source code: {get_source_url()}."
                        ),
                        normal_style,
                    )
                )
            except Exception as _credits_e:
                logger.warning(f"Credits section skipped: {_credits_e}")

            # Footer
            story.append(Spacer(1, 20))
            footer_style = ParagraphStyle(
                "Footer",
                parent=styles["Normal"],
                fontSize=9,
                textColor=colors.grey,
                alignment=TA_CENTER,
            )
            story.append(
                Paragraph(
                    "Generated by ZaroPGx - Pharmacogenomic Analysis Platform",
                    footer_style,
                )
            )

            # Page number callback (bottom-right, subtle gray)
            def _add_page_number(canvas_obj, doc_obj):
                try:
                    canvas_obj.saveState()
                    page_num_text = f"Page {canvas_obj.getPageNumber()}"
                    canvas_obj.setFont("Helvetica", 9)
                    canvas_obj.setFillColor(colors.grey)
                    text_width = canvas_obj.stringWidth(page_num_text, "Helvetica", 9)
                    x = doc_obj.pagesize[0] - doc_obj.rightMargin - text_width
                    y = 12 * mm  # slightly above bottom margin
                    canvas_obj.drawString(x, y, page_num_text)
                finally:
                    canvas_obj.restoreState()

            # Build PDF with page number on every page
            doc.build(
                story, onFirstPage=_add_page_number, onLaterPages=_add_page_number
            )
            logger.info(f"PDF generated successfully using {self.name}: {output_path}")
            return True

        except ImportError as e:
            logger.error(f"ReportLab not available: {e}")
            return False
        except Exception as e:
            logger.error(f"ReportLab PDF generation failed: {e}", exc_info=True)
            return False


class WeasyPrintGenerator(PDFGenerator):
    """WeasyPrint-based PDF generator."""

    def __init__(self):
        # Raise here rather than at generate_pdf time: every construction site in
        # PDFGeneratorFactory._initialize_generators already wraps this in
        # `except ImportError`, so this is what stops the factory from announcing
        # WeasyPrint as the active engine when it cannot actually render.
        if not _HAS_WEASYPRINT:
            raise ImportError("WeasyPrint is not available in this environment")
        self.name = "WeasyPrint"

    def generate_pdf(
        self,
        template_data: Dict[str, Any],
        output_path: str,
        workflow_diagram: Optional[bytes] = None,
    ) -> bool:
        """Generate PDF using WeasyPrint."""
        try:
            # Checked up front: everything below this point is wasted work otherwise
            # (full Jinja render plus a temp HTML file) before the engine is even reached.
            if not _HAS_WEASYPRINT:
                raise ImportError("WeasyPrint is not available in this environment")

            logger.info(f"Using {self.name} as fallback for PDF generation")

            # Generate proper HTML using the PDF template structure
            # This ensures we get the right template for PDF generation
            try:
                # Get the template directory path
                template_dir = os.path.join(os.path.dirname(__file__), "templates")
                # autoescape matches the other two renderers of this template.
                # report_template.html marks the one genuinely-markup field
                # (the drug recommendation body) |safe explicitly, so escaping
                # here only affects values that should never have been markup:
                # gene names, diplotypes, sample identifiers, filenames.
                env = Environment(
                    loader=FileSystemLoader(template_dir),
                    autoescape=select_autoescape(["html", "xml"]),
                )
                # Load-bearing. report_template.html filters through
                # `activity_score_num`, and Jinja resolves filters at *compile*
                # time -- so a bare Environment does not render a report without
                # the score, it raises TemplateAssertionError out of get_template()
                # below and this whole generator fails. Both other renderers of
                # this template register it (generator.py, both Environments).
                register_report_template_helpers(env)

                # Use the PDF template (report_template.html) for proper PDF generation
                template = env.get_template("report_template.html")

                # Build the template data structure expected by report_template.html
                report_data = {
                    "patient_id": template_data.get("patient_id", "Unknown"),
                    "report_id": template_data.get("report_id", "Unknown"),
                    "sample_identifier": template_data.get(
                        "sample_identifier", template_data.get("patient_id", "Unknown")
                    ),
                    "report_date": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S UTC"
                    ),
                    "diplotypes": template_data.get("diplotypes", []),
                    "recommendations": template_data.get("recommendations", []),
                    # Pass TSV-driven Executive Summary rows when provided
                    "execsum_from_tsv": template_data.get("execsum_from_tsv"),
                    "disclaimer": get_disclaimer(),
                    # The job's credits when the caller has them; otherwise
                    # everything that could have run.
                    "credits": template_data.get("credits") or build_report_credits(),
                    **report_branding_context(),
                    "workflow": template_data.get("workflow", {}),
                    "workflow_diagram": template_data.get("workflow_diagram", {}),
                    "header_text": template_data.get("header_text", ""),
                    # Add workflow warnings/alerts for report display
                    "workflow_warnings": template_data.get("workflow_warnings", []),
                    "pharmcat_assume_ref_methodology": template_data.get(
                        "pharmcat_assume_ref_methodology"
                    ),
                    # Forwarded for the same reason as the paragraph above it: the PDF
                    # rebuilds its own context dict, so a key missing here renders as
                    # nothing at all rather than as an error.
                    "gvcf_provenance": template_data.get("gvcf_provenance"),
                    # liftover_provenance was missing from this dict entirely, so
                    # report_template.html's "Reference build:" line -- the only place a
                    # reader learns the analyzed coordinates are not the uploaded
                    # file's -- silently rendered nothing in the PDF while rendering
                    # fine in the HTML. Pre-existing, found while adding the line above,
                    # and the same one-word failure: a key this dict does not carry is
                    # not an error, it is an omission.
                    "liftover_provenance": template_data.get("liftover_provenance"),
                    # The third instance of the same omission, and the reason the
                    # comment above is worth keeping: the array paragraph was added
                    # with consumer arrays and never forwarded here, so an array
                    # report said what the file carried in the HTML and nothing at
                    # all in the PDF -- which is the copy a reader keeps. A guard in
                    # tests/test_pdf_forwards_provenance.py now asserts this dict
                    # carries every provenance line the shared template reads.
                    "array_provenance": template_data.get("array_provenance"),
                    # 159: run-derived provenance, forwarded from template_data
                    "genome_build": template_data.get("genome_build"),
                    "named_allele_matcher_version": template_data.get(
                        "named_allele_matcher_version"
                    ),
                    "pharmcat_data_version": template_data.get("pharmcat_data_version"),
                }
                # The run's diagram, drawn once by generate_report from its job steps
                # (app/visualizations/job_workflow.py): the PNG, or the steps as text.
                job_diagram = template_data.get("job_workflow_diagram") or {}
                report_data["workflow_png_file_url"] = ""
                report_data["workflow_png_data_uri"] = job_diagram.get(
                    "png_data_uri", ""
                )
                report_data["workflow_png_style"] = job_diagram.get("pdf_style", "")
                report_data["workflow_html_fallback"] = (
                    ""
                    if report_data["workflow_png_data_uri"]
                    else job_diagram.get("html", "")
                )

                # Ensure header_text is available in report_data
                try:
                    if not report_data.get("header_text"):
                        pid = str(report_data.get("patient_id") or "").strip()
                        rid = str(report_data.get("report_id") or "").strip()
                        out_dir = Path(output_path).parent
                        candidates = []
                        if rid:
                            candidates.append(out_dir / f"{rid}.header.txt")
                        if pid:
                            candidates.append(out_dir / f"{pid}.header.txt")
                        for p in out_dir.glob("*.header.txt"):
                            if p not in candidates:
                                candidates.append(p)
                        for cand in candidates:
                            if cand.exists():
                                report_data["header_text"] = cand.read_text(
                                    encoding="utf-8", errors="ignore"
                                )
                                break
                except Exception:
                    pass

                # Generate the HTML content using the PDF template
                html_content = template.render(**report_data)
                logger.info(
                    f"Generated HTML content using PDF template for {self.name}: {len(html_content)} characters"
                )

                # Add PDF-specific CSS optimizations
                pdf_optimization_css = """
                <style>
                    /* PDF-specific optimizations */
                    @page {
                        size: A4;
                        margin: 16mm;
                        @bottom-right {
                            content: "Page " counter(page) " of " counter(pages);
                            font-size: 10px;
                            color: #888;
                        }
                    }
                    @page header-page {
                        size: A4;
                        margin: 8mm;
                        @bottom-right {
                            content: "Page " counter(page) " of " counter(pages);
                            font-size: 10px;
                            color: #888;
                        }
                    }
                    /* Monospaced header text: full width, normal flow (no card) */
                    .file-header { font-family: 'Courier New', monospace; font-size: 12px; white-space: pre; background-color: transparent; border: none; padding: 0; border-radius: 0; line-height: 1.35; tab-size: 4; overflow: visible; }
                    .header-note { font-size: 0.95em; color: #555; margin: 0 0 8px 0; }
                    .header-section { page-break-before: always !important; margin: 0 !important; padding: 0 !important; page: header-page; }
                    
                    /* Give workflow its own page and fill printable area */
                    .workflow-section {
                        page-break-before: always !important;
                        page-break-after: always !important;
                        margin: 0 !important;
                        padding: 0 !important;
                    }
                    .workflow-figure {
                        margin: 0 !important;
                        padding: 0 !important;
                        background: #ffffff !important;
                        border: none !important;
                        border-radius: 0 !important;
                        width: 178mm !important;   /* 210mm - 32mm */
                        height: 265mm !important;  /* 297mm - 32mm */
                    }
                    .workflow-figure img,
                    .workflow-figure svg {
                        width: 100% !important;
                        height: 100% !important;
                        object-fit: contain !important;
                        background: #ffffff !important;
                        border-radius: 0 !important;
                        display: block !important;
                        margin: 0 auto !important;
                    }
                </style>
                """

                # Insert the CSS optimization + SVG text visibility CSS into the HTML head
                if "<head>" in html_content:
                    svg_text_css = """
                    <style>
                    .workflow-figure svg text,
                    .workflow-figure svg tspan {
                        fill: #000000 !important;
                        color: #000000 !important;
                        font-family: Arial, sans-serif !important;
                        font-size: 12px !important;
                        visibility: visible !important;
                        opacity: 1 !important;
                    }
                    </style>
                    """
                    html_content = html_content.replace(
                        "<head>", f"<head>{pdf_optimization_css}{svg_text_css}"
                    )
                else:
                    svg_text_css = """
                    <style>
                    .workflow-figure svg text,
                    .workflow-figure svg tspan {
                        fill: #000000 !important;
                        color: #000000 !important;
                        font-family: Arial, sans-serif !important;
                        font-size: 12px !important;
                        visibility: visible !important;
                        opacity: 1 !important;
                    }
                    </style>
                    """
                    html_content = f"<head>{pdf_optimization_css}{svg_text_css}</head>{html_content}"

            except Exception as e:
                logger.warning(
                    f"Failed to generate HTML using PDF template: {e}, using fallback template"
                )

                # Fallback to basic template if PDF template generation fails
                html_template = """
                <!DOCTYPE html>
                <html>
                <head>
                    <meta charset="UTF-8">
                    <title>Pharmacogenomic Report</title>
                    <style>
                        @page { size: A4; margin: 16mm; }
                        body { font-family: Arial, sans-serif; font-size: 12px; }
                        .title { font-size: 18px; font-weight: bold; text-align: center; color: #2c3e50; margin-bottom: 20px; }
                        .section { margin-bottom: 15px; }
                        .section-title { font-size: 14px; font-weight: bold; color: #2c3e50; margin-bottom: 8px; }
                        .content { margin-bottom: 6px; }
                        .footer { text-align: center; color: #7f8c8d; font-size: 9px; margin-top: 30px; }
                    </style>
                </head>
                <body>
                    <div class="title">Pharmacogenomic Report</div>
                    
                    <div class="section">
                        <div class="section-title">Sample Information</div>
                        <div class="content"><strong>Sample ID:</strong> {{ patient_id or 'N/A' }}</div>
                        <div class="content"><strong>Report ID:</strong> {{ report_id or 'N/A' }}</div>
                    </div>
                    
                    <div class="section">
                        <div class="section-title">Analysis Results</div>
                        {% if analysis_results %}
                            {% for key, value in analysis_results.items() %}
                                {% if value %}
                                <div class="content"><strong>{{ key }}:</strong> {{ value }}</div>
                                {% endif %}
                            {% endfor %}
                        {% else %}
                        <div class="content">No analysis results available</div>
                        {% endif %}
                    </div>
                    
                    <div class="footer">
                        Generated by ZaroPGx - Pharmacogenomic Analysis Platform
                    </div>
                </body>
                </html>
                """

                # Prepare template data for fallback template
                template_data_copy = template_data.copy()
                html_content = Template(html_template).render(**template_data_copy)

            # Create temporary HTML file
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".html", delete=False, encoding="utf-8"
            ) as f:
                f.write(html_content)
                temp_html_path = f.name

            try:
                # Generate PDF using WeasyPrint
                font_config = FontConfiguration()
                html_doc = HTML(filename=temp_html_path)
                html_doc.write_pdf(output_path, font_config=font_config)

                logger.info(
                    f"PDF generated successfully using {self.name} fallback: {output_path}"
                )
                return True

            finally:
                # Clean up temporary file
                if os.path.exists(temp_html_path):
                    os.unlink(temp_html_path)

        except ImportError as e:
            logger.error(f"WeasyPrint not available: {e}")
            return False
        except Exception as e:
            logger.error(f"WeasyPrint PDF generation failed: {e}", exc_info=True)
            return False
