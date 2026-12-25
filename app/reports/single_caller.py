"""Calls nothing in ZaroPGx can confirm: CYP2D6 and CYP2A6.

PyPGx is the only caller ZaroPGx has for either gene. PharmCAT takes CYP2D6 from it
as an outside call and records no reading of its own, and does not call CYP2A6. Every
other gene PharmCAT calls on an alignment run is read by both callers and compared
(app/reports/caller_agreement.py), so these two were the calls printed with nothing
behind them, and on the 61 GeT-RM genomes they held 7 of the report's 38 wrong calls.
Both of PyPGx's structural CYP2D6 misses had the total copy number right, which no depth
check can catch: one had the copies on the wrong chromosome, the other read a second *36
as *10 (scripts/getrm/caller-augmentation.md).

Said the way a clinical report states a limitation: a short flag beside the call and
the limitation itself once, under Alerts and Warnings, as information rather than a
warning. The structural-variant sentence covers only the genes whose copy number PyPGx
measured: without read depth the copy-number note and alert (app/reports/copy_number.py)
already say what the call cannot show.
"""

from __future__ import annotations

import html
from typing import Any, Dict, Mapping, Optional, Sequence

from app.reports.copy_number import pypgx_called
from app.reports.marks import INFO_SVG

CALLER = "PyPGx"

# Each gene's structural variants, as a clinical report would list them.
GENES = {
    "CYP2D6": "gene deletions, duplications and CYP2D6/CYP2D7 hybrid alleles",
    "CYP2A6": "the gene deletion, duplications and CYP2A6/CYP2A7 hybrid alleles",
}

# Measured on CYP2D6 only (GeT-RM: a copy's allele wrong in Tandem2A, its chromosome in
# Tandem2B), so said for it only.
_ARRANGEMENT = {"CYP2D6"}

CALL_NOTE = f"Single caller ({CALLER}); not independently confirmed (see Alerts)"


def _not_confirmed(genes: str) -> str:
    return (
        f"{CALLER} is the only caller ZaroPGx has for {genes}, so the "
        f"{'call has' if ' and ' not in genes else 'calls have'} not been confirmed "
        "by a second caller or an orthogonal method."
    )


def _structural(gene: str) -> str:
    sentence = (
        f"Short-read sequencing resolves {gene} structural variants "
        f"({GENES[gene]}) with limited accuracy"
    )
    if gene in _ARRANGEMENT:
        sentence += (
            "; the copy number may be correct while the allele assigned to a copy, or "
            "the arrangement of copies between the two chromosomes, is not"
        )
    return sentence + "."


def fhir_note(gene: str, copy_number_measured: bool) -> str:
    """The limitation in full, for the exported genotype Observation."""
    gene = gene.upper()
    note = "Not independently confirmed. " + _not_confirmed(gene)
    if copy_number_measured:
        note += " " + _structural(gene)
    return note


def annotate_genes(genes: Sequence[Any]) -> Dict[str, bool]:
    """Mark every called CYP2D6 and CYP2A6 row whose call is PyPGx's, in place;
    returns {gene: whether its copy number was measured} for the alert. Run after
    the copy-number notes, which say whether it was."""
    # Imported here: generator imports this module.
    from app.reports.generator import gene_was_called

    found: Dict[str, bool] = {}
    for row in genes or []:
        if not isinstance(row, dict):
            continue
        gene = str(row.get("gene") or "").strip().upper()
        if gene not in GENES or not pypgx_called(row):
            continue
        if not gene_was_called(row.get("diplotype")):
            continue
        measured = not row.get("copy_number_not_assessed")
        row["single_caller"] = {
            "call_note": CALL_NOTE,
            "fhir_note": fhir_note(gene, measured),
        }
        found[gene] = measured
    return found


def alert(found: Mapping[str, bool]) -> Optional[Dict[str, str]]:
    """Alerts and Warnings' entry, in the informational tone, or None."""
    if not found:
        return None
    genes = " and ".join(html.escape(g) for g in found)
    text = _not_confirmed(genes)
    measured = [g for g, m in found.items() if m]
    if measured:
        text += " " + " ".join(_structural(g) for g in measured)
    return {
        "tone": "info",
        "html": (
            f"<p>{INFO_SVG} <strong>Not independently confirmed:</strong> "
            f"{text}</p>"
        ),
    }
