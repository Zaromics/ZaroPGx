# app/reports/cyp2d6_copy_number_gate.py
"""Withhold CYP2D6's verdict when the run could not measure copy number.

AMP/CAP's Tier 1 set for CYP2D6 includes "interrogation of CYP2D6 gene
duplications/multiplications" (Pratt VM et al, J Mol Diagn 2021, PMC8579245), which is
not an allele in PharmCAT's ``uncalledHaplotypes``, so the Tier 1 gate cannot check it.
PyPGx's record answers it: ``copy_number.genes_without_copy_number`` lists the genes it
called without its copy-number models.

Why withhold rather than annotate: from CPIC's frequency and allele-activity tables, a
phenotype called from small variants alone is in the wrong activity-score band for about
1 person in 9, mostly an ultrarapid metabolizer (``*1/*1x2``) or an intermediate one
(``*1/*5``, where the deletion leaves the other copy reading homozygous) printed as
normal. PharmCAT does not call CYP2D6 from a VCF for the same reason. Withholding only
where copy number could change the band was measured and rejected: it could in 93.5% of
the diplotypes callable from small variants.

Not touched: an alignment at whole-genome depth (PyPGx's models run at a median of 15x
or more), and a CYP2D6 call made elsewhere and given through OUTSIDECALLSOVERRIDE.

``REPORT_CYP2D6_WITHOUT_COPY_NUMBER`` keeps the call; the report then states the rate.
"""

from __future__ import annotations

from html import escape
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.reports.copy_number import MISSED, pypgx_called
from app.reports.marks import CAUTION_SVG

# Shared with the Tier 1 gate, so both gates agree on what counts as a call and empty the
# same keys.
from app.reports.tier1_gate import _CALL_KEYS, _holds_a_call
from app.reports.withheld import REASONS
from app.utils.env import env_flag

#: AMP/CAP names duplication interrogation for CYP2D6 only.
GENE = "CYP2D6"

#: copy_number.py's words for what small variants cannot show.
_MISSES = MISSED[GENE]

#: Share of people whose phenotype band such a call gets wrong (CPIC's tables).
WRONG_BAND_RATE = "1 in 9"

#: Replaces the Tier 1 gate's reason on the drug cards.
NO_CALL_REASON = REASONS["cyp2d6_withheld"]

#: The environment variable for the instance default.
OVERRIDE_SETTING = "REPORT_CYP2D6_WITHOUT_COPY_NUMBER"

#: The job metadata key upload stores the run's choice under.
OVERRIDE_KEY = "report_cyp2d6_without_copy_number"


def override_requested(job_metadata: Optional[Mapping[str, Any]] = None) -> bool:
    """Whether to report CYP2D6 without its copy number.

    The job's stored choice, else the environment (a report rebuilt without its job, by
    /reprocess-report).
    """
    if isinstance(job_metadata, Mapping) and OVERRIDE_KEY in job_metadata:
        return bool(job_metadata.get(OVERRIDE_KEY))
    return env_flag(OVERRIDE_SETTING, False)


def _rows_to_withhold(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
) -> List[Dict[str, Any]]:
    """The CYP2D6 rows that show a PyPGx call made without copy number.

    A call PyPGx did not make (a laboratory's, through OUTSIDECALLSOVERRIDE) is left
    alone: whoever made it may have measured copy number.
    """
    if isinstance(genes_without_copy_number, str):
        return []
    named = {str(g or "").strip().upper() for g in genes_without_copy_number or []}
    if GENE not in named:
        return []
    return [
        row
        for row in rows or []
        if isinstance(row, dict)
        and str(row.get("gene") or "").strip().upper() == GENE
        and _holds_a_call(row)
        and pypgx_called(row)
    ]


def would_withhold(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
) -> bool:
    """Whether there is a verdict to withhold; the override path discloses it."""
    return bool(_rows_to_withhold(rows, genes_without_copy_number))


def withhold_cyp2d6_without_copy_number(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
    *,
    override: bool = False,
) -> bool:
    """Empty CYP2D6's verdict where copy number was not measured; whether it did.

    Edits the report's gene rows in place. With ``override`` they are left as they are,
    with copy_number.py's note beside the call.
    """
    if override:
        return False
    found = _rows_to_withhold(rows, genes_without_copy_number)
    for row in found:
        # A row that holds a call has one of these. Read before the keys are cleared.
        genotype = str(row.get("diplotype_display") or row.get("diplotype"))
        # PyPGx's count of positions it read as reference for want of data. A row with
        # no diplotype stops showing it, so it stays with the genotype repeated here.
        if row.get("positions_note"):
            genotype = f"{genotype} ({row['positions_note']})"
        for key in _CALL_KEYS:
            if key in row:
                row[key] = ""
        row["no_call_note"] = (
            f"Copy number was not assessed, so this gene was not called: a call from "
            f"small variants alone would miss {_MISSES}, and AMP/CAP's minimum set for "
            f"CYP2D6 includes interrogating gene duplications. From small variants "
            f"alone the genotype was {genotype}."
        )
        row["cyp2d6_withheld"] = {
            "gene": GENE,
            "snv_diplotype": genotype,
            "misses": _MISSES,
            # The bundle's sentence, rendered by app/reports/withheld.py.
            "fhir_note": (
                f"No genotype is reported: {NO_CALL_REASON}, and a call from small "
                f"variants alone would miss {_MISSES}. AMP/CAP's minimum allele set "
                f"for CYP2D6 includes interrogating gene duplications. An alignment "
                f"with whole-genome depth, or a CYP2D6 call from a laboratory that "
                f"measured copy number, would resolve it."
            ),
        }
    return bool(found)


def note_override(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
) -> bool:
    """With the override on, mark each CYP2D6 row the gate would have withheld, so an
    export says what the page's alert says; whether there was one."""
    found = _rows_to_withhold(rows, genes_without_copy_number)
    for row in found:
        row["copy_number_override"] = {
            "fhir_note": (
                f"Reported without copy number, by configuration "
                f"({OVERRIDE_SETTING}): this call rests on small variants alone, "
                f"which cannot show {_MISSES}. About {WRONG_BAND_RATE} people called "
                f"this way fall in the wrong activity-score band. Treat it as "
                f"unconfirmed until copy number is measured."
            )
        }
    return bool(found)


def withheld_alert(rows: Optional[Sequence[Any]]) -> Optional[str]:
    """The alert for a withheld CYP2D6, or None. Read from the row's mark."""
    records = [
        row["cyp2d6_withheld"]
        for row in rows or []
        if isinstance(row, dict) and row.get("cyp2d6_withheld")
    ]
    if not records:
        return None
    record = records[0]
    return (
        f"<p>{CAUTION_SVG} <strong>CYP2D6 was not called: its copy number could not be "
        f"measured.</strong> A call from small variants alone would miss "
        f"{escape(record['misses'])}, any of which can change the phenotype. From small "
        f"variants alone the genotype was "
        f"{escape(record['snv_diplotype'])}. An alignment (BAM or CRAM) with "
        f"whole-genome depth, or a CYP2D6 call from a laboratory that measured copy "
        f"number, would resolve it.</p>"
    )


def overridden_alert() -> str:
    """The alert for a CYP2D6 call shown without copy number."""
    return (
        f"<p>{CAUTION_SVG} <strong>CYP2D6 is reported without its copy number, by "
        f"configuration.</strong> This call rests on small variants alone, which cannot "
        f"show {escape(_MISSES)}. Measured against CPIC's published allele frequencies, "
        f"a CYP2D6 phenotype called this way falls in the wrong activity-score band for "
        f"about {WRONG_BAND_RATE} people, most often an ultrarapid or intermediate "
        f"metabolizer reported as normal. It is shown because "
        f"<code>{OVERRIDE_SETTING}</code> is set for this run. Treat the phenotype and "
        f"any guidance below it as unconfirmed until copy number is measured.</p>"
    )
