"""Whether a gate withheld a gene's verdict, for every surface that has to know.

The AMP/CAP Tier 1 gate (tier1_gate.py) and the CYP2D6 copy-number gate
(cyp2d6_copy_number_gate.py) each mark a row they empty with their own key, which holds
the bundle's sentence as ``fhir_note``. Readers ask here rather than naming one key:
the Executive Summary and the FHIR export named ``tier1_withheld`` alone, so the second
gate's genes came back as calls. A new gate adds its key to MARKS.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

#: In the order the gates run, so a row with two marks gives the first one's reason.
MARKS = ("tier1_withheld", "cyp2d6_withheld")

#: Why, by mark: the clause after "had its verdict withheld:" on the page and in the
#: bundle. A new mark needs one.
REASONS = {
    "tier1_withheld": "the data could not assess the alleles a clinical test must assess",
    "cyp2d6_withheld": "its copy number could not be measured",
}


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


def reasons(rows: Optional[Sequence[Any]]) -> Dict[str, str]:
    """{gene: why its verdict was withheld} over the withheld rows, upper-cased."""
    found: Dict[str, str] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        gene = str(row.get("gene") or "").strip().upper()
        for mark in MARKS:
            if gene and isinstance(row.get(mark), Mapping) and row[mark]:
                found.setdefault(gene, REASONS[mark])
    return found


def reason_clause(genes: Sequence[str], why: Mapping[str, str]) -> str:
    """The reason the genes share, else each gene's own."""
    if len({why[gene] for gene in genes}) == 1:
        return why[genes[0]]
    return "; ".join(f"{gene}: {why[gene]}" for gene in genes)


def guidance_note(genes: Iterable[Any], why: Mapping[str, str]) -> Optional[str]:
    """What to say with advice whose every gene was withheld, or None.

    The report's rule: one gene that still has a call keeps the advice unqualified.
    """
    if isinstance(genes, str):
        genes = [genes]
    symbols = sorted({str(g or "").strip().upper() for g in genes or []} - {""})
    if not symbols or any(symbol not in why for symbol in symbols):
        return None
    whose = "its" if len(symbols) == 1 else "their"
    return (
        f"No genotype under this guidance. {', '.join(symbols)} had {whose} verdict "
        f"withheld: {reason_clause(symbols, why)}, so no genotype-based action "
        f"follows from it."
    )


def notes(row: Any) -> List[str]:
    """What the bundle should say about this row's withheld verdict, if anything."""
    found = record(row) or {}
    note = found.get("fhir_note")
    return [str(note)] if isinstance(note, str) and note.strip() else []
