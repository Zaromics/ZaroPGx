"""The two gates, for rows read back from the database.

The report applies them to the rows it builds. An export of a job with no saved report
data, and the PharmCAT API, read PharmCAT's rows as it stored them, and served a
withheld call as a call. PharmCATDataService applies this to everything it hands out
except the report's own read.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from app.reports.actionable import actionable_findings
from app.reports.copy_number import genes_without_copy_number
from app.reports.cyp2d6_copy_number_gate import (
    GENE,
    note_override,
    override_requested,
    withhold_cyp2d6_without_copy_number,
)
from app.reports.tier1_gate import withhold_inadequate_calls
from app.reports.withheld import called_genes, guidance_note, reasons

logger = logging.getLogger(__name__)

REPORT_DIR = Path(os.getenv("REPORT_DIR", "/data/reports"))


def _pypgx_results(job_id: Optional[str]) -> Dict[str, Any]:
    """The job's pypgx_result.json from its report directory, or {}."""
    try:
        job_id = str(uuid.UUID(str(job_id)))
    except ValueError:
        return {}
    name = "pypgx_result.json"
    for path in [*REPORT_DIR.glob(f"*/{job_id}/{name}"), REPORT_DIR / job_id / name]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


def _credit_pypgx(rows: List[Any], results: Mapping[str, Any]) -> None:
    """Mark the CYP2D6 outside call that is PyPGx's, as generator.generate_report
    does: the copy-number gate leaves a call made elsewhere alone."""
    record = (results.get("results") or {}).get(GENE)
    record = record if isinstance(record, Mapping) else {}
    theirs = "".join(str(record.get("diplotype") or "").split())
    for row in rows:
        if (
            theirs
            and str(row.get("gene") or "").upper() == GENE
            and str(row.get("call_source") or "").upper() == "OUTSIDE"
            and "".join(str(row.get("diplotype") or "").split()) == theirs
        ):
            row["tool_source"] = "PyPGx"


def apply(
    data: Dict[str, Any],
    job_metadata: Optional[Mapping[str, Any]] = None,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Withhold in ``data`` (PharmCATDataService's shape) what the report withholds,
    in place, and say so beside each recommendation resting on it.

    A gate that cannot run leaves the calls as stored, as in the report.
    """
    rows = [row for row in data.get("genes") or [] if isinstance(row, dict)]
    try:
        withhold_inadequate_calls(
            rows,
            {
                "genes": {
                    str(row.get("gene")): {
                        "geneSymbol": row.get("gene"),
                        "uncalledHaplotypes": row.get("uncalled_haplotypes") or [],
                    }
                    for row in rows
                }
            },
        )
        results = _pypgx_results(job_id)
        _credit_pypgx(rows, results)
        unmeasured = genes_without_copy_number(results)
        override = override_requested(job_metadata)
        withhold_cyp2d6_without_copy_number(rows, unmeasured, override=override)
        if override:
            note_override(rows, unmeasured)
        why = reasons(rows)
        called = called_genes(rows)
        for drug in data.get("drugRecommendations") or []:
            for rec in drug.get("recommendations") or []:
                genes = rec.get("recommendation_genes") or drug.get("genes")
                note = guidance_note(genes, why, called)
                if note:
                    rec["withheld_note"] = note
        if "actionable_findings" in data:
            data["actionable_findings"] = actionable_findings(
                rows, data.get("drugRecommendations")
            )
    except Exception as e:
        logger.warning("Gates not applied to stored rows: %s", e, exc_info=True)
    return data
