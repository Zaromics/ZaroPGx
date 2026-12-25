"""Whether a gate withheld a gene's verdict, for every surface that has to know.

The AMP/CAP Tier 1 gate (tier1_gate.py) and the CYP2D6 copy-number gate
(cyp2d6_copy_number_gate.py) each mark a row they empty with their own key, which holds
the bundle's sentence as ``fhir_note``. Readers ask here rather than naming one key:
the Executive Summary and the FHIR export named ``tier1_withheld`` alone, so the second
gate's genes came back as calls. A new gate adds its key to MARKS.
"""

from __future__ import annotations

from html import escape
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from app.reports.evidence import NO_RECOMMENDATION_TEXT
from app.reports.marks import CAUTION_SVG

#: In the order the gates run, so a row with two marks gives the first one's reason.
MARKS = ("tier1_withheld", "cyp2d6_withheld")

#: Why, by mark: the clause after "had its verdict withheld:" on the page and in the
#: bundle. A new mark needs one.
REASONS = {
    "tier1_withheld": "the data could not assess the alleles a clinical test must assess",
    "cyp2d6_withheld": "its copy number could not be measured",
}


def holds_a_call(row: Mapping[str, Any]) -> bool:
    """Whether this row currently shows a verdict there is something to withhold.

    Deliberately not ``gene_was_called``: that answers "did a caller produce this", and
    the question here is "does the reader see a diplotype". PharmCAT's own
    ``Unknown/Unknown`` is not a call and must not be re-withheld -- it already has its
    own reason, and overwriting it would replace a specific one with this general one.
    """
    for key in ("diplotype_display", "diplotype"):
        value = str(row.get(key) or "").strip()
        if not value:
            continue
        lowered = value.lower()
        if "unknown" in lowered or lowered in {"n/a", "na", "-", "."}:
            continue
        return True
    return False


def called_genes(rows: Optional[Sequence[Any]]) -> Set[str]:
    """The genes whose row shows a call, upper-cased."""
    found = {
        str(row.get("gene") or "").strip().upper()
        for row in rows or []
        if isinstance(row, Mapping) and holds_a_call(row)
    }
    found.discard("")
    return found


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


def _symbols(genes: Iterable[Any]) -> List[str]:
    if isinstance(genes, str):
        genes = [genes]
    return sorted({str(g or "").strip().upper() for g in genes or []} - {""})


def rec_genes(rec: Mapping[str, Any]) -> List[str]:
    """The genes one recommendation rests on, upper-cased."""
    return _symbols(
        rec.get("recommendation_genes") or rec.get("genes") or rec.get("gene")
    )


def standing(
    genes: Iterable[Any], why: Mapping[str, str], called: Optional[Set[str]] = None
) -> Optional[Dict[str, Any]]:
    """How guidance resting on ``genes`` stands once the gates have run: None where
    none of them was withheld; else the withheld ones ("genes"), why ("reason"), the
    others with a call ("called") and whether there are any ("state": "part", else
    "none"). "counts": whether its prescribing changes are the called genes' to count
    (the bundle's code). "charts": whether the network, the charts and the actionable
    findings keep the card, as any card a gene with a call is on, labeled (the
    owner's call, 2026-12-25; 0.4.8 kept them unlabeled).

    ``called``: the genes with a call; None takes every gene not withheld to have one.
    """
    symbols = _symbols(genes)
    withheld = [symbol for symbol in symbols if symbol in why]
    if not withheld:
        return None
    rest = [symbol for symbol in symbols if symbol not in why]
    uncalled = [s for s in rest if called is not None and s not in called]
    partly = len(uncalled) < len(rest)
    clause = reason_clause(withheld, why)
    if uncalled and not partly:
        was = "was" if len(uncalled) == 1 else "were"
        clause += f", and {', '.join(uncalled)} {was} not called"
    return {
        "genes": withheld,
        "reason": clause,
        "state": "part" if partly else "none",
        "called": [s for s in rest if s not in uncalled],
        "counts": partly,
        "charts": partly,
    }


def card_key(drug: Any, rec: Mapping[str, Any]) -> tuple:
    """One card of the report: one text of one drug's guideline, as the templates
    group recommendations."""
    return (
        drug,
        rec.get("recommendation") or "",
        rec.get("classification") or "",
        rec.get("guideline_source") or "General",
    )


def gene_options(
    recs: Sequence[Tuple[Any, Mapping[str, Any]]],
) -> Dict[tuple, Set[tuple]]:
    """{(drug, guideline source, GENE): the results its conditions were written for},
    over (drug, recommendation) pairs."""
    found: Dict[tuple, Set[tuple]] = {}
    for drug, rec in recs:
        for gene, phenotype, diplotypes in rec.get("conditions") or []:
            key = (drug, rec.get("guideline_source") or "General", str(gene).upper())
            found.setdefault(key, set()).add((phenotype, tuple(diplotypes)))
    return found


def _normal(recs: Sequence[Tuple[Any, Mapping[str, Any]]], gene: str) -> bool:
    """Whether every result these recommendations were looked up with for ``gene``
    is a normal one. A gene they hold no condition for counts as normal; a condition
    with no phenotype does not."""
    return all(
        part.strip().lower().startswith("normal")
        for _, rec in recs
        for name, phenotype, _ in rec.get("conditions") or []
        if str(name).upper() == gene
        for part in str(phenotype).split(" or ")
    )


def card_standing(
    recs: Sequence[Tuple[Any, Mapping[str, Any]]],
    why: Mapping[str, str],
    called: Optional[Set[str]] = None,
) -> List[Optional[Dict[str, Any]]]:
    """For each (drug, recommendation), how the card holding it stands, or None.

    A card is headed with every gene its recommendations rest on, and its note answers
    for all of them. "none": no gene on it holds a call. "chosen": its text was looked
    up with a withheld result -- the card's results for that gene are not all of the
    drug's, or there is only the one, which is all PharmCAT writes for most drugs.
    "part": a withheld gene is on it while another holds a call, and no result of
    the withheld gene picked the text.

    A "chosen" card still "counts" where every withheld result it was looked up with
    is a normal one: whatever it changes then comes from the called genes (a TPMT poor
    metabolizer's alternative drug, beside a NUDT15 normal that was withheld), and a
    result that is not normal after all would add to it. Otherwise the change may be
    the withheld gene's own, and the bundle's Task is left without its code. The
    network, the charts and the actionable findings keep the card either way
    ("charts"), counting it for the called genes and never for the withheld one.
    """
    options = gene_options(recs)
    cards: Dict[tuple, List[int]] = {}
    for index, (drug, rec) in enumerate(recs):
        cards.setdefault(card_key(drug, rec), []).append(index)
    found: List[Optional[Dict[str, Any]]] = [None] * len(recs)
    for indexes in cards.values():
        card = [recs[i] for i in indexes]
        stands = standing([g for _, rec in card for g in rec_genes(rec)], why, called)
        if not stands:
            continue
        # No text of its own: CPIC's warfarin entry points to its dosing algorithm,
        # the same whatever a gene's result is, and PharmCAT writes it as the one
        # annotation that "only one option" would read as a pick.
        if stands["state"] == "part" and has_own_text(card[0][1]):
            drug, source = card[0][0], card[0][1].get("guideline_source") or "General"
            mine = gene_options(card)
            for gene in stands["genes"]:
                key = (drug, source, gene)
                if key in mine and (
                    len(options[key]) == 1 or mine[key] != options[key]
                ):
                    counts = all(_normal(card, g) for g in stands["genes"])
                    looked_up = [
                        g for g in stands["genes"] if (drug, source, g) in mine
                    ]
                    stands = dict(
                        stands, state="chosen", counts=counts, looked_up=looked_up
                    )
                    break
        for i in indexes:
            found[i] = stands
    return found


def _and(names: Sequence[str]) -> str:
    """ "A", "A and B", "A, B and C"."""
    names = list(names)
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def has_own_text(rec: Mapping[str, Any]) -> bool:
    """Whether a recommendation has a text of its own. CPIC's warfarin entry has none:
    it points to its dosing algorithm. The JSON lane holds nothing there, the database
    lane its placeholder."""
    text = str(rec.get("recommendation") or "").strip()
    return bool(text) and text != NO_RECOMMENDATION_TEXT


def chosen_tail(
    genes: Sequence[str], called: Sequence[str], counts: bool, subject: str = "it"
) -> str:
    """What follows the reason in a "chosen" card's note, without its full stop.

    ``counts``: the withheld gene's result it was looked up with was a normal one --
    which is what the withheld call said, and this report cannot confirm. The card's
    changes are kept for the called genes either way (``charted``); a normal result
    is also what lets its bundle Task keep a code (``counted``).
    """
    if counts:
        a, s = ("a ", "") if len(genes) == 1 else ("", "s")
        tail = (
            f"so {subject} was looked up with {a}normal result{s} for "
            f"{_and(genes)}, which this report cannot confirm"
        )
    else:
        tail = f"so {subject} cannot be applied as written"
    if called:
        s, verb = ("", "stands") if len(called) == 1 else ("s", "stand")
        tail += f"; the result{s} for {_and(called)} still {verb}"
    return tail


def _credited(
    rec: Mapping[str, Any], stands: Mapping[str, Any], names: Any, allowed: Any
) -> bool:
    """Whether some change is one of the called genes' rather than a withheld gene's,
    where the standing ``allowed`` it; and a "chosen" card that changes nothing is not
    read as no change."""
    if not allowed:
        return False
    changes = rec.get("prescribing_changes")
    source = rec.get("change_genes") or rec.get("recommendation_genes") or []
    kept = [g for g in source if str(g).strip().upper() not in names]
    if changes and not kept:
        return False
    return not (stands.get("state") == "chosen" and not changes)


def counted(rec: Mapping[str, Any], stands: Mapping[str, Any], names: Any) -> bool:
    """Whether this recommendation's changes are the called genes' to count, as a
    Task's code requires: the rule behind the bundle's codes. A "chosen" card whose
    withheld result was not a normal one is not, though the charts keep it
    (``charted``), so a card can be charted and left uncoded, never the reverse."""
    return _credited(rec, stands, names, stands.get("counts"))


def charted(rec: Mapping[str, Any], stands: Mapping[str, Any], names: Any) -> bool:
    """Whether the network and the charts keep this recommendation, counting its
    changes for the called genes: the rule ``tier1_gate`` applies, and
    ``actionable.actionable_genes`` through ``_picked_by`` and its own per-gene skip.
    A standing stamped before "charts" existed reads by its ``counts``."""
    return _credited(rec, stands, names, stands.get("charts", stands.get("counts")))


def sentence(
    genes: Sequence[str], reason: str, state: str, tail: str = ""
) -> Tuple[str, str]:
    """The card note's lead and what follows it (the templates say the same)."""
    whose = "its" if len(genes) == 1 else "their"
    had = f"{', '.join(genes)} had {whose} verdict withheld: {reason}"
    if state == "part":
        return "Part of this guidance has no genotype under it.", f"{had}."
    if state == "none":
        lead = "No genotype under this guidance."
        return lead, f"{had}, so no genotype-based action follows from it."
    lead = "This guidance was chosen with a withheld call."
    return lead, f"{had}, {tail or 'so it cannot be applied as written'}."


def note_for(stands: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The card note for the bundle and the API, or None."""
    if not stands:
        return None
    lead, rest = sentence(
        stands["genes"],
        stands["reason"],
        stands["state"],
        chosen_tail(
            stands.get("looked_up") or stands["genes"],
            stands.get("called") or [],
            bool(stands.get("counts")),
        ),
    )
    return f"{lead} {rest}"


def pharmcat_files_alert(rows: Optional[Sequence[Any]]) -> Optional[str]:
    """The alert that PharmCAT's own files still show what was withheld, or None.

    They are delivered beside the report as PharmCAT wrote them, and PharmCAT is handed
    PyPGx's CYP2D6 call, so they print it with its drug advice. The alert names the
    genes, once each, and says not to rely on those files for them.
    """
    genes = sorted(gene_symbols(rows))
    if not genes:
        return None
    named = escape(_and(genes))
    calls = "call" if len(genes) == 1 else "calls"
    return (
        f"<p>{CAUTION_SVG} <strong>PharmCAT's own files still show the withheld "
        f"{calls} for {named}.</strong> Its HTML, JSON and TSV are delivered as "
        f"PharmCAT wrote them, drug advice included; do not rely on them for "
        f"{named}.</p>"
    )


def notes(row: Any) -> List[str]:
    """What the bundle should say about this row's withheld verdict, if anything."""
    found = record(row) or {}
    note = found.get("fhir_note")
    return [str(note)] if isinstance(note, str) and note.strip() else []
