"""What is kept or served beside the report's pages says what the pages say.

``scrub``: the report's data -- kept for the FHIR export and on the job, and served by
the API -- held the ungated actionable findings, the withheld genes' conditions and
implications, and PharmCAT's notes naming the call.

``apply``: the two gates, for rows read back from the database. An export of a job with
no saved report data, and the PharmCAT API, read PharmCAT's rows as it stored them and
served a withheld call as a call. PharmCATDataService applies this to everything it
hands out except the report's own read.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import (
    Any,
    Collection,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
)

from app.pharmcat.pharmcat_messages import names_a_call
from app.reports.actionable import actionable_findings
from app.reports.copy_number import genes_without_copy_number
from app.reports.cyp2d6_copy_number_gate import (
    GENE,
    note_override,
    override_requested,
    withhold_cyp2d6_without_copy_number,
)
from app.reports.tier1_gate import withhold_inadequate_calls
from app.reports.withheld import (
    called_genes,
    card_standing,
    note_for,
    reasons,
    rec_genes,
)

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


def stamp(drug_recommendations: Any, why: Mapping[str, str], called: Set[str]) -> None:
    """Put "withheld_standing" (app/reports/withheld.card_standing) on each
    recommendation of the data's ``drugRecommendations`` that rests on a withheld
    gene. One already there is kept: it was read before the conditions came out."""
    pairs = []
    for drug in drug_recommendations or []:
        if not isinstance(drug, dict):
            continue
        for rec in drug.get("recommendations") or []:
            if isinstance(rec, dict):
                # A recommendation naming no gene rests on the drug's.
                if not rec_genes(rec):
                    rec["recommendation_genes"] = list(drug.get("genes") or [])
                pairs.append((drug.get("drug"), rec))
    for (_, rec), stands in zip(pairs, card_standing(pairs, why, called)):
        if stands and "withheld_standing" not in rec:
            rec["withheld_standing"] = stands


def messages_without_calls(
    messages: Sequence[Mapping[str, Any]], withheld: Collection[str]
) -> List[Mapping[str, Any]]:
    """PharmCAT's stored messages less those naming a withheld gene's call."""
    return [
        message
        for message in messages or []
        if str(message.get("gene_symbol") or "").upper() not in withheld
        or not names_a_call(message)
    ]


def scrub(data: Dict[str, Any], rows: Sequence[Any]) -> None:
    """Take the withheld calls out of the report's data, in place: after the gates
    have emptied ``rows``."""
    why = reasons(rows)
    if not why:
        return
    stamp(data.get("drugRecommendations"), why, called_genes(rows))
    for drug in data.get("drugRecommendations") or []:
        for rec in (drug.get("recommendations") or []) if drug else []:
            if not isinstance(rec, dict) or not set(rec_genes(rec)) & set(why):
                continue
            rec.pop("implications", None)
            if rec.get("conditions"):
                rec["conditions"] = [
                    c for c in rec["conditions"] if str(c[0]).upper() not in why
                ]
    for key in ("messages", "warning_messages"):
        if data.get(key):
            data[key] = messages_without_calls(data[key], why)
    if "actionable_findings" in data:
        data["actionable_findings"] = actionable_findings(
            rows, data.get("drugRecommendations")
        )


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
        scrub(data, rows)
        for drug in data.get("drugRecommendations") or []:
            for rec in drug.get("recommendations") or []:
                note = note_for(rec.get("withheld_standing"))
                if note:
                    rec["withheld_note"] = note
    except Exception as e:
        logger.warning("Gates not applied to stored rows: %s", e, exc_info=True)
    return data
