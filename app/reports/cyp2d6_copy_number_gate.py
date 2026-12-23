# app/reports/cyp2d6_copy_number_gate.py
"""Withhold CYP2D6's verdict when the run could not measure copy number.

The other half of the AMP/CAP minimum set for this gene. ``app/pharmcat/amp_tier1.py``
holds its SNV alleles and checks them against the alleles PharmCAT says it could not
assess; AMP's Tier 1 for CYP2D6 also requires "interrogation of CYP2D6 gene
duplications/multiplications" (Pratt VM et al, J Mol Diagn 2021, PMC8579245), which is
not an allele in ``uncalledHaplotypes`` and cannot be judged from it. The question is
answered from PyPGx's own record instead -- did its copy-number models run for CYP2D6 --
which ``app/reports/copy_number.genes_without_copy_number`` already computes for the
notes it writes.

WHY A VERDICT AND NOT A NOTE, measured. Until this gate, a CYP2D6 call from small
variants alone kept its phenotype and its drug guidance, with a note beside it saying
copy number was not assessed. From CPIC's published frequency and allele-activity tables
(the working files and the script are in ~/zaropgx-validation/cyp2d6-copy-number), that
call puts the phenotype in the wrong activity-score band for about **1 person in 9**,
between about 1 in 20 and 1 in 4 depending on biogeographic group. The two commonest
directions are the two that matter most:

    Ultrarapid   printed as Normal         *1/*1x2, *1/*2x2  -- the codeine case
    Intermediate printed as Normal         *1/*5, *2/*5      -- the deletion is invisible

A *5 is hemizygous, so the remaining copy reads homozygous: PharmCAT's own documentation
puts it as "these hemizygous variants will be falsely presented as homozygous in the
VCF", and declines the call for exactly this reason -- "we do NOT recommend calling
CYP2D6 from VCF", because the alleles are "beyond the scope of what can be called from
SNPs or INDELs in a VCF file". ZaroPGx was making the call PharmCAT refuses to make, and
then printing PharmCAT's guidance text beside it. For comparison, the sparse-input case
the Tier 1 gate has withheld since November (CYP2C9 called from 2 of its 88 positions)
reaches fewer people than this does.

WHY NOT ONLY WHERE IT WOULD CHANGE THE ANSWER. Asking instead "could copy number move
this diplotype's phenotype band" was measured too, over every diplotype callable from
small variants: it could in 93.5% of them. The 6.5% it would spare are nearly all
``*10/*X`` Intermediate combinations, whose frequency is itself skewed by group, so the
carve-out buys little and distributes unevenly. One rule, stated once, holds instead.

WHAT IS NOT TOUCHED. An alignment with whole-genome depth, where PyPGx's models ran
(docker/pypgx's prepare_sv_inputs, >= 15x median): CYP2D6 is not in the list and nothing
here fires. An outside CYP2D6 call this pipeline did not make -- a laboratory's, through
OUTSIDECALLSOVERRIDE -- is not in PyPGx's results either, so it is left alone: its maker
may well have measured copy number.

THE OVERRIDE. ``REPORT_CYP2D6_WITHOUT_COPY_NUMBER`` keeps the call, for a user who knows
what it rests on; ``.env`` sets the instance default and the upload page decides per job,
as PharmCAT's assume-reference options already do. It never makes the report quieter.
An overridden row carries ``cyp2d6_gate_overridden``, ``overridden_alert`` states the
measured rate, and the existing copy-number note stays beside the call, because a gate
that can be turned off without the report saying so is the fail-open this exists to
prevent.
"""

from __future__ import annotations

from html import escape
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.reports.copy_number import MISSED, pypgx_called
from app.reports.marks import CAUTION_SVG

# The same keys the AMP/CAP Tier 1 gate clears, and the same test for whether a row
# shows a verdict at all. Imported rather than restated: two gates that empty a row
# differently, or disagree about what counts as a call, are two ways for the report to
# drift (app/reports/tier1_gate.py says why the row is emptied rather than flagged).
from app.reports.tier1_gate import _CALL_KEYS, _holds_a_call
from app.utils.env import env_flag

#: The gene this gate is about. AMP names duplication interrogation in its minimum set
#: for CYP2D6; it publishes no such requirement for the other structural-variant genes,
#: which keep their calls and the note copy_number.py already writes beside them.
GENE = "CYP2D6"

#: What a call from small variants alone cannot show for it, in copy_number.py's words,
#: so the withheld reason and the note on an overridden call cannot drift apart.
_MISSES = MISSED[GENE]

#: The measured share of people whose phenotype band would be wrong, from CPIC's
#: frequency and activity tables. Stated as a rate, never as a confidence score: see
#: amp_tier1.py's "NO SCORE".
WRONG_BAND_RATE = "1 in 9"

#: Why the guidance resting on CYP2D6 has no genotype under it, for the drug card.
#: The Tier 1 gate's own clause names unassessed alleles, which is not what happened
#: here, so this replaces it (tier1_gate.mark_recommendations_without_a_call).
NO_CALL_REASON = "its copy number could not be measured"

#: The setting that keeps the call, named in the overridden alert so a reader who did
#: not set it can find out who did.
OVERRIDE_SETTING = "REPORT_CYP2D6_WITHOUT_COPY_NUMBER"


#: The key upload writes into the job's metadata, having resolved the form choice
#: against the instance default.
OVERRIDE_KEY = "report_cyp2d6_without_copy_number"


def override_requested(job_metadata: Optional[Mapping[str, Any]] = None) -> bool:
    """Whether this run was told to report CYP2D6 without its copy number.

    The job's own metadata first: upload resolved the form choice against the instance
    default and stored the answer, so a job uploaded with the box unticked keeps that
    answer on an instance whose default is on. Then the environment, for a report built
    without a job behind it (/reprocess-report), where the instance default is all
    there is. Unset everywhere means the gate is on.
    """
    if isinstance(job_metadata, Mapping) and OVERRIDE_KEY in job_metadata:
        return bool(job_metadata.get(OVERRIDE_KEY))
    return env_flag(OVERRIDE_SETTING, False)


def _applies(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
) -> bool:
    """Whether any row is a CYP2D6 call of this pipeline's, made without copy number."""
    if isinstance(genes_without_copy_number, str) or not genes_without_copy_number:
        return False
    named = {str(name or "").strip().upper() for name in genes_without_copy_number}
    if GENE not in named:
        return False
    return any(
        isinstance(row, dict)
        and str(row.get("gene") or "").strip().upper() == GENE
        and _holds_a_call(row)
        and pypgx_called(row)
        for row in rows or []
    )


def would_withhold(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
) -> bool:
    """Whether the gate has something to withhold, asked without withholding it.

    What the override path needs: the call is being shown, and the report still has to
    say what it rests on. Reads the same rows and the same list the gate itself does, so
    the alert cannot describe a run the gate would have left alone.
    """
    return _applies(rows, genes_without_copy_number)


def withhold_cyp2d6_without_copy_number(
    rows: Optional[Sequence[Any]],
    genes_without_copy_number: Optional[Sequence[str]],
    *,
    override: bool = False,
) -> bool:
    """Empty CYP2D6's verdict when its copy number was not measured; whether it did.

    In place, on the report's own gene rows. ``genes_without_copy_number`` is that
    function's list from ``app/reports/copy_number.py``: the genes PyPGx called with no
    copy-number call. Returns True when a verdict was withheld, so the caller can raise
    the alert and annotate the guidance that rested on it.

    A row is touched only when all of these hold:

    * the gene is CYP2D6 -- AMP's minimum set names duplication interrogation for it
      alone;
    * CYP2D6 is in ``genes_without_copy_number``, so PyPGx called it and its
      copy-number models did not run;
    * the row currently shows a call. PharmCAT's ``Unknown/Unknown`` keeps its own
      reason;
    * the call on that row is PyPGx's, its own or the one PharmCAT took from it as an
      outside call. A CYP2D6 call this pipeline did not make -- a laboratory's, through
      OUTSIDECALLSOVERRIDE -- is left alone, exactly as ``copy_number.py`` leaves it
      without a note: its maker may have measured copy number, and nothing here knows
      that they did not.

    With ``override`` set this does nothing at all and returns False: the call stays as
    it was, and ``would_withhold`` is what tells the caller there is something to
    disclose. No marker goes on the row, because the row already carries
    ``copy_number.py``'s note -- a second one would be the same sentence twice.
    """
    if override or not _applies(rows, genes_without_copy_number):
        return False

    withheld = False
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("gene") or "").strip().upper() != GENE:
            continue
        if not _holds_a_call(row):
            continue
        # The same provenance test copy_number.annotate_copy_number uses, so the gate
        # and the note it replaces act on exactly the same rows. A lab's outside call
        # is nobody here's to withhold.
        if not pypgx_called(row):
            continue
        # Kept before the keys are cleared: the genotype from small variants is true,
        # and a reader who knows what it rests on can still use it.
        snv_diplotype = str(row.get("diplotype_display") or row.get("diplotype") or "")
        for key in _CALL_KEYS:
            if key in row:
                row[key] = ""
        row["no_call_note"] = (
            f"Copy number was not assessed, so this gene was not called: a call from "
            f"small variants alone would miss {_MISSES}, and AMP/CAP's minimum set for "
            f"CYP2D6 includes interrogating gene duplications. From small variants "
            f"alone the genotype was {snv_diplotype}."
            if snv_diplotype
            else (
                f"Copy number was not assessed, so this gene was not called: a call "
                f"from small variants alone would miss {_MISSES}."
            )
        )
        row["cyp2d6_withheld"] = {
            "gene": GENE,
            "snv_diplotype": snv_diplotype,
            "misses": _MISSES,
            # The bundle's words, beside the page's, so they cannot drift
            # (app/reports/withheld.py renders it).
            "fhir_note": (
                f"No genotype is reported: {NO_CALL_REASON}, and a call from small "
                f"variants alone would miss {_MISSES}. AMP/CAP's minimum allele set "
                f"for CYP2D6 includes interrogating gene duplications. An alignment "
                f"with whole-genome depth, or a CYP2D6 call from a laboratory that "
                f"measured copy number, would resolve it."
            ),
        }
        withheld = True
    return withheld


def _marked(rows: Optional[Sequence[Any]], key: str) -> List[Dict[str, Any]]:
    """The rows carrying one of this module's marks, in the order they appear."""
    return [row for row in rows or [] if isinstance(row, dict) and row.get(key)]


def withheld_alert(rows: Optional[Sequence[Any]]) -> Optional[str]:
    """One alert for a withheld CYP2D6, and what would resolve it. None if nothing was.

    Built from the rows rather than from a returned flag, so it can only describe an
    edit that was actually made -- the shape ``tier1_gate.withheld_alert`` uses, and the
    one-paragraph form the report's other input alerts use.
    """
    marked = _marked(rows, "cyp2d6_withheld")
    if not marked:
        return None
    record = marked[0]["cyp2d6_withheld"]
    misses = escape(str(record.get("misses") or _MISSES))
    genotype = escape(str(record.get("snv_diplotype") or ""))
    said = (
        f" From small variants alone the genotype was {genotype}." if genotype else ""
    )
    return (
        f"<p>{CAUTION_SVG} <strong>CYP2D6 was not called: its copy number could not be "
        f"measured.</strong> A CYP2D6 result rests on how many copies of the gene are "
        f"present as much as on its small variants, and this input cannot show them, so "
        f"the call would miss {misses}. A whole-gene deletion leaves the remaining copy "
        f"reading as homozygous, and an extra copy cannot be seen at all, so a result "
        f"here would read as a normal one rather than as an untested one.{said} An "
        f"alignment (BAM or CRAM) with whole-genome depth, or a CYP2D6 call from a "
        f"laboratory that measured copy number, would resolve it.</p>"
    )


def overridden_alert() -> str:
    """The alert for a CYP2D6 call let through without copy number.

    What the reader needs is the rate, not the reassurance: the call is shown, and this
    says how often such a call lands in the wrong phenotype band, and which setting
    decided to show it. Raised by the caller when ``would_withhold`` is True and the
    override is on.
    """
    return (
        f"<p>{CAUTION_SVG} <strong>CYP2D6 is reported without its copy number, by "
        f"configuration.</strong> This call rests on small variants alone, which cannot "
        f"show {escape(_MISSES)}. Measured against CPIC's published allele frequencies, "
        f"a CYP2D6 phenotype called this way falls in the wrong activity-score band for "
        f"about {WRONG_BAND_RATE} people, most often an ultrarapid metabolizer reported "
        f"as normal or an intermediate metabolizer reported as normal. It is shown "
        f"because <code>{OVERRIDE_SETTING}</code> is set for this run; without it the "
        f"gene would not be called. Treat the phenotype and any guidance below it as "
        f"unconfirmed until copy number is measured.</p>"
    )
