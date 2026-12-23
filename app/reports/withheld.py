"""Which gate withheld a gene's verdict -- asked once, for every surface.

Two gates empty a gene's verdict, for different reasons: the AMP/CAP Tier 1 gate when
the run could not assess an allele a clinical assay must assess
(app/reports/tier1_gate.py), and the CYP2D6 copy-number gate when copy number was not
measured (app/reports/cyp2d6_copy_number_gate.py). Each marks the row with its own key,
because each owes the reader a different sentence.

Every surface that has to know *whether* a verdict was withheld asks here instead of
naming one key, which is what went wrong: the Executive Summary and the FHIR export were
written against ``tier1_withheld`` alone, so the second gate's genes came back as calls
on the page a reader sees first and went out of the bundle as a bare "Unknown". A third
gate adds its key to MARKS and inherits every reader.

The sentence for the bundle is NOT composed here. Each gate writes its own ``fhir_note``
into its mark, as ``single_caller``, ``caller_disagreement`` and ``unlisted_flag``
already do, so the reason stays with the code that knows it and cannot drift from what
the page says.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Set

#: Every mark that means "this row's verdict was withheld", in the order a row carrying
#: more than one should be read: the Tier 1 gate runs first, so its reason is the first
#: one that applied.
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
        str((row or {}).get("gene") or "").strip().upper()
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
