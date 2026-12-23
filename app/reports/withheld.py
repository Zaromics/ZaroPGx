"""Whether a gate withheld a gene's verdict, for every surface that has to know.

The AMP/CAP Tier 1 gate (tier1_gate.py) and the CYP2D6 copy-number gate
(cyp2d6_copy_number_gate.py) each mark a row they empty with their own key, which holds
the bundle's sentence as ``fhir_note``. Readers ask here rather than naming one key:
the Executive Summary and the FHIR export named ``tier1_withheld`` alone, so the second
gate's genes came back as calls. A new gate adds its key to MARKS.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Set

#: In the order the gates run, so a row with two marks gives the first one's reason.
MARKS = ("tier1_withheld", "cyp2d6_withheld")


def record(row: Any) -> Optional[Mapping[str, Any]]:
    """The withholding mark this row carries, or None."""
    if not isinstance(row, Mapping):
        return None
    for mark in MARKS:
        found = row.get(mark)
        if isinstance(found, Mapping) and found:
            return found
    return None


def was_withheld(row: Any) -> bool:
    """Whether a gate emptied this row's verdict."""
    return record(row) is not None


def gene_symbols(rows: Optional[Sequence[Any]]) -> Set[str]:
    """The genes whose verdict a gate withheld, upper-cased."""
    found = {
        str(row.get("gene") or "").strip().upper()
        for row in rows or []
        if was_withheld(row)
    }
    found.discard("")
    return found


def notes(row: Any) -> List[str]:
    """What the bundle should say about this row's withheld verdict, if anything."""
    found = record(row) or {}
    note = found.get("fhir_note")
    return [str(note)] if isinstance(note, str) and note.strip() else []
