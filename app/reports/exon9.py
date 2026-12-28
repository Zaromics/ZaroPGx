"""Where CYP2D6 exon 9 contradicts the printed *36 count.

*36 carries CYP2D7's exon 9, so the share of CYP2D6-type reads there counts *36
copies. The pypgx lane writes that count into ``read_phase.json`` (docker/pypgx/
exon9_share.py); this compares it with the printed call.

When the printed call names *36 and its predicted share lies outside the count's
99.9% interval, the report adds a sample-level note that exon 9 contradicts the
printed *36 count. The printed diplotype and activity score stay as called: the
count cannot say which chromosome a copy is on, and naming a replacement would
print an arrangement these reads do not show.

A call whose predicted share still fits the interval is left alone, even when
two arrangements hold the same copies.
"""

from __future__ import annotations

import html
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.reports.copy_number import pypgx_called
from app.reports.marks import CAUTION_SVG
from app.reports.withheld import was_withheld

#: The hybrids whose exon 9 is CYP2D7's.
CYP2D7_EXON9 = {"*36", "*68"}
CYP2D7_COPIES = 2


def copies(diplotype: str) -> Optional[List[str]]:
    """Every CYP2D6 copy a diplotype names, or None when it cannot be read."""
    text = re.sub(r"(\*\w+)\s*\(\*\w+\)", r"\1", str(diplotype or ""))
    text = re.sub(r"[()\s]", "", text)
    if text.count("/") != 1:
        return None
    named: List[str] = []
    for token in re.split(r"[/+]", text):
        match = re.fullmatch(r"(\*\d+)(?:x(\d+))?", token)
        if not match:
            return None
        named += [match[1]] * int(match[2] or 1)
    return [allele for allele in named if allele != "*5"]


def expected_share(diplotype: str) -> Optional[float]:
    """The CYP2D6-type share this diplotype predicts at exon 9."""
    named = copies(diplotype)
    if named is None:
        return None
    own = sum(allele not in CYP2D7_EXON9 for allele in named)
    return own / (len(named) + CYP2D7_COPIES)


def _printed(row: Mapping[str, Any]) -> str:
    return str(row.get("diplotype") or "")


def _names_star36(diplotype: str) -> bool:
    named = copies(diplotype)
    return bool(named) and "*36" in named


def _count(evidence: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    block = evidence.get("exon9") if isinstance(evidence, Mapping) else None
    if not isinstance(block, Mapping):
        return None
    if str(block.get("status")) != "done" or block.get("too_few"):
        return None
    if block.get("low") is None or block.get("high") is None:
        return None
    return block


def contradicted(row: Mapping[str, Any], evidence: Mapping[str, Any]) -> Optional[dict]:
    """The count that rules out this row's printed *36 count, or None."""
    if str(row.get("gene") or "").strip().upper() != "CYP2D6":
        return None
    printed = _printed(row)
    if not _names_star36(printed):
        return None
    predicted = expected_share(printed)
    block = _count(evidence)
    if predicted is None or block is None:
        return None
    low = float(block["low"])
    high = float(block["high"])
    if low <= predicted <= high:
        return None
    return {
        "printed": printed,
        "predicted": predicted,
        "share": block.get("share"),
        "reads": block.get("reads"),
        "low": low,
        "high": high,
    }


def call_note() -> str:
    return "Exon 9 contradicts the printed *36 count (see Alerts)."


def summary_note(found: Mapping[str, Any]) -> str:
    share = found.get("share")
    reads = found.get("reads")
    low = found.get("low")
    high = found.get("high")
    predicted = found.get("predicted")
    detail = ""
    if share is not None and reads is not None and low is not None and high is not None:
        detail = (
            f" The share of CYP2D6-type exon 9 reads is {float(share):.3f} "
            f"({int(reads)} reads, 99.9% interval {float(low):.2f}-{float(high):.2f})"
        )
        if predicted is not None:
            detail += f"; the printed call predicts {float(predicted):.2f}"
        detail += "."
    return (
        "Exon 9 contradicts the printed *36 count."
        + detail
        + " The printed diplotype and activity score are unchanged. "
        "These reads do not show which chromosome each copy is on. "
        "See Alerts and Warnings."
    )


def fhir_note(found: Mapping[str, Any]) -> str:
    return summary_note(found).replace(" See Alerts and Warnings.", "")


def _reported(row: Mapping[str, Any]) -> bool:
    return pypgx_called(row) and not was_withheld(row)


def annotate_genes(
    genes: Sequence[Any], evidence: Mapping[str, Any]
) -> Dict[str, dict]:
    """Mark a CYP2D6 row whose printed *36 count exon 9 contradicts, in place."""
    found: Dict[str, dict] = {}
    if not isinstance(evidence, Mapping):
        return found
    for row in genes or []:
        if not isinstance(row, dict) or not _reported(row):
            continue
        detail = contradicted(row, evidence)
        if not detail:
            continue
        row["exon9_conflict"] = {
            "call_note": call_note(),
            "note": summary_note(detail),
            "fhir_note": fhir_note(detail),
            **detail,
        }
        found[str(row.get("gene") or "CYP2D6")] = detail
    return found


def alert(found: Mapping[str, Mapping[str, Any]]) -> Optional[str]:
    """Alerts and Warnings' entry for a printed *36 count exon 9 contradicts."""
    if not found:
        return None
    genes = ", ".join(html.escape(gene) for gene in found)
    return (
        f"<p>{CAUTION_SVG} <strong>Exon 9 contradicts the printed *36 count:</strong> "
        f"{genes}. *36 carries CYP2D7's exon 9, so the share of CYP2D6-type reads "
        "there counts *36 copies. That count does not match the printed call. The "
        "printed diplotype and activity score are unchanged. These reads do not "
        "show which chromosome each copy is on, so no replacement diplotype is "
        "named.</p>"
    )
