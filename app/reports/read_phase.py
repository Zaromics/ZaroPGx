"""Where the reads contradict the arrangement a printed call asserts.

PyPGx phases with Beagle, from a reference panel, with no read evidence behind it. A
diplotype resting on two heterozygous variants asserts that the two sit on one
chromosome or on two, and the reads can check that without a phaser: count the
fragments carrying both positions. The counting is done where the reads are
(docker/pypgx/read_phase.py, which writes ``read_phase.json``); this reads that file,
works out what each printed call asserts, and says so where the two disagree.

When the reads rule HG00589's CYP2D6 ``*2/*21`` out and name two or three remaining
arrangements, the report prints those remaining possibilities as the call:
``*1/*21`` or ``*21/*39``. A single remaining name is not printed as the call, and
no other sample's printed call is rewritten. The notes say the reads contradict
``*2/*21``, not the remaining possibilities. The caller's diplotype stays on the
row; the phenotype and activity score stay as printed, Intermediate Metabolizer,
activity 1.0.

Measured over the 61 GeT-RM genomes (scripts/getrm/arrangement.py): 719 pairs of
heterozygous defining variants within 1 kb, 413 of which the reads decide, and 411 of
those agreeing with the call. So this writes nothing at all for 59 of 61 genomes, and
the note it does write is rare by construction. The two it found were CYP2D6
``*2/*21`` in HG00589, where 7 fragments to 0 put the ``*2`` cores on the ``*21``
chromosome, making GeT-RM's ``*1/*21`` -- one of three CYP2D6 calls the stack gets
wrong, and the same call Illumina's Cyrius fixes
(scripts/getrm/caller-augmentation.md) -- and CYP2F1 ``*1/*2`` in NA19026, a gene with
no dosing guideline.

**Only a row whose printed call is PyPGx's own is marked** (CYP2D6, and a gene in
``pypgx_preferred_over_pharmcat``). For a gene the report prints PharmCAT's call for,
PyPGx's arrangement is not the printed one, so a note about it would question a call
the reader cannot see. ``app/reports/pharmcat_phase.py`` reads the same file's counts
against PharmCAT's own call.
"""

from __future__ import annotations

import html
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.reports.copy_number import pypgx_called
from app.reports.marks import CAUTION_SVG
from app.reports.withheld import was_withheld

logger = logging.getLogger(__name__)

# What the phasing it questions is called, in every note this module writes.
PHASER = "Beagle"


# What the pypgx wrapper's /read-phase writes and main.nf's PyPGxReadPhase publishes
# into the report directory.
RESULT_FILE = "read_phase.json"


def read_result(report_dir: str) -> dict:
    """read_phase.json, or {} for a run that has none.

    No file is the normal case: a VCF upload has no reads to check, and a run that
    predates this check has no file. Either way it costs the note, not the report.
    """
    path = Path(report_dir or ".") / RESULT_FILE
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s: %s", RESULT_FILE, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _details(pypgx_results: Any, gene: str) -> Mapping[str, Any]:
    """PyPGx's details for one gene in this run, or {}."""
    results = (
        pypgx_results.get("results") if isinstance(pypgx_results, Mapping) else None
    )
    if not isinstance(results, Mapping):
        return {}
    for name, result in results.items():
        if str(name).strip().upper() != gene.upper() or not isinstance(result, Mapping):
            continue
        details = result.get("details")
        if result.get("success") and isinstance(details, Mapping):
            return details
    return {}


def asserted(pypgx_results: Any, gene: str) -> Dict[frozenset, str]:
    """{the two variants}: "cis" or "trans", as this gene's printed call places them.

    A variant that defines an allele on both haplotypes places nothing -- the call
    says it is on both chromosomes, which no pair of positions can contradict -- so it
    is left out.
    """
    details = _details(pypgx_results, gene)
    defines: Dict[str, set] = {}
    for supporting in details.get("supporting_variants") or []:
        if not isinstance(supporting, Mapping):
            continue
        names = {
            str(item.get("variant"))
            for item in supporting.get("variants") or []
            if isinstance(item, Mapping) and item.get("variant")
        }
        defines[str(supporting.get("allele"))] = names

    side: Dict[str, set] = {}
    for number, key in ((1, "haplotype1"), (2, "haplotype2")):
        for allele in details.get(key) or []:
            for variant in defines.get(str(allele), ()):
                side.setdefault(variant, set()).add(number)

    out: Dict[frozenset, str] = {}
    placed = [v for v, numbers in side.items() if len(numbers) == 1]
    for i, a in enumerate(placed):
        for b in placed[i + 1 :]:
            out[frozenset((a, b))] = "cis" if side[a] == side[b] else "trans"
    return out


def contradicted(evidence: Mapping[str, Any], pypgx_results: Any) -> Dict[str, dict]:
    """Gene -> the strongest pair whose arrangement the reads contradict.

    One pair per gene: a note names the gene's call, not each pair, and the pair with
    the most fragments behind it is the one worth quoting.
    """
    if str(evidence.get("status")) != "done":
        return {}
    by_gene: Dict[str, Dict[frozenset, str]] = {}
    found: Dict[str, dict] = {}
    for row in evidence.get("pairs") or []:
        if not isinstance(row, Mapping):
            continue
        shows = row.get("shows")
        gene = str(row.get("gene") or "").strip().upper()
        if shows not in ("cis", "trans") or not gene:
            continue
        if gene not in by_gene:
            by_gene[gene] = asserted(pypgx_results, gene)
        says = by_gene[gene].get(frozenset((str(row.get("a")), str(row.get("b")))))
        if says is None or says == shows:
            continue
        fragments = int(row.get("cis") or 0) + int(row.get("trans") or 0)
        if fragments > int(found.get(gene, {}).get("fragments") or 0):
            found[gene] = {
                "a": str(row.get("a")),
                "b": str(row.get("b")),
                "distance": row.get("distance"),
                "says": says,
                "shows": shows,
                "cis": int(row.get("cis") or 0),
                "trans": int(row.get("trans") or 0),
                "fragments": fragments,
            }
    return found


def _where(shows: str) -> str:
    return "the same chromosome" if shows == "cis" else "opposite chromosomes"


def allowed_names(evidence: Mapping[str, Any], gene: str, printed: Any) -> List[str]:
    """The diplotypes the reads' own arrangement allows, when they rule out the
    printed one.

    The pypgx lane names them with PyPGx's own ranking (docker/pypgx/read_phase.py),
    and there is more than one when a variant no fragment reaches could sit either
    way: HG00589's CYP2D6 is *1/*21 or *21/*39, both of them not the printed *2/*21.
    Nothing is said when the printed call is among them -- then the reads have not
    ruled it out, whatever a single pair showed.
    """
    entry = ((evidence.get("names") or {}).get(gene)) or {}
    allows = [str(name) for name in (entry.get("allows") or [])]
    if not allows:
        return []
    shown = str(printed or "").replace(" ", "")
    if any(_same(name, shown) for name in allows):
        return []
    return allows


def _same(left: str, right: str) -> bool:
    """Two diplotypes naming the same pair of alleles, in either order."""
    return sorted(left.split("/")) == sorted(right.split("/"))


def _phenotypes_for(
    evidence: Mapping[str, Any], gene: str, printed: Any
) -> Optional[Tuple[bool, List[str]]]:
    """(whether the reads' reading keeps the printed phenotype, the phenotypes).

    ``None`` when there is nothing to say either way: PyPGx has no phenotype for the
    gene, or the row prints none to compare against.
    """
    entry = ((evidence.get("names") or {}).get(gene)) or {}
    phenotypes = [str(p) for p in (entry.get("phenotypes") or []) if p]
    if not phenotypes:
        return None
    shown = str(printed or "").strip()
    if not shown:
        return None
    same = len(phenotypes) == 1 and phenotypes[0].casefold() == shown.casefold()
    return same, phenotypes


def phenotype_note(
    evidence: Mapping[str, Any], gene: str, printed: Any
) -> Optional[str]:
    """Whether the reads' arrangement would change the phenotype, where it is known.

    A diplotype paired the wrong way is not always a patient reported the wrong way.
    HG00589's CYP2D6 is an Intermediate Metabolizer read as *2/*21, *1/*21 or
    *21/*39, so the printed label is wrong and nothing downstream of it is. Saying so
    is the difference between a note a reader must act on and one they need only
    know about.
    """
    answer = _phenotypes_for(evidence, gene, printed)
    if answer is None:
        return None
    same, phenotypes = answer
    if same:
        return "the phenotype above is the same either way"
    return "this would make the phenotype " + _names_phrase(phenotypes)


def phenotype_tag(
    evidence: Mapping[str, Any], gene: str, printed: Any
) -> Optional[str]:
    """``phenotype_note``'s answer in the words the row beside the call has for it.

    The sentence form is still printed, in the Executive Summary's note, which has
    the width of the page; this prints in a cell 19% of the table wide. See
    ``call_note``.
    """
    answer = _phenotypes_for(evidence, gene, printed)
    if answer is None:
        return None
    same, phenotypes = answer
    return "same phenotype" if same else _names_phrase(phenotypes)


# More readings than this is a list rather than a statement. The service already
# works out what every reading agrees on, and that is said instead: a gene with one
# decided pair and five variants no fragment reaches allows 32 arrangements, which
# belongs in neither the note beside the call nor the one-page Executive Summary.
MAX_NAMES = 3


def arrangement_phrase(found: Mapping[str, Any]) -> str:
    """What the reads' own arrangement would be called, in as few words as it takes.

    The readings themselves where there are few enough to read, and otherwise the
    part of them they all agree on -- HG00589's CYP2D6 is *1/*21 or *21/*39, and
    what both say is that one chromosome is *21.
    """
    names = [str(n) for n in (found.get("allows") or []) if n]
    if 0 < len(names) <= MAX_NAMES:
        return f"their arrangement would be {_names_phrase(names)}"
    settles = [str(a) for a in (found.get("settles") or []) if a]
    if names and settles:
        return (
            "the reads do not reach enough of its variants to name the pair, but "
            f"every arrangement they allow carries {_names_phrase(settles)}"
        )
    return ""


def arrangement_tag(found: Mapping[str, Any]) -> str:
    """``arrangement_phrase`` in the words the row beside the call has for it.

    The long form explains why it cannot name the pair; the row has no space for the
    explanation, and ``summary_note`` gives it under the same call in the Executive
    Summary. See ``call_note``.
    """
    names = [str(n) for n in (found.get("allows") or []) if n]
    if 0 < len(names) <= MAX_NAMES:
        return f"they read {_names_phrase(names)}"
    settles = [str(a) for a in (found.get("settles") or []) if a]
    if names and settles:
        return f"every reading they allow carries {_names_phrase(settles)}"
    return ""


def settled_names(evidence: Mapping[str, Any], gene: str) -> List[str]:
    """The alleles every arrangement the reads allow agrees on, from the service."""
    entry = ((evidence.get("names") or {}).get(gene)) or {}
    return [str(a) for a in (entry.get("settles") or []) if a]


def _names_phrase(names: Sequence[str]) -> str:
    """ "*1/*21", or "*1/*21 or *21/*39" for the readings the reads leave open."""
    names = list(names)
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " or " + names[-1]


def call_note(found: Mapping[str, Any]) -> str:
    """The line beside the call, in one short sentence.

    It prints inside the gene table's Diplotype column, 19% of the table's width,
    where the wording it replaced ran 213 characters with the readings named and 268
    with them unreachable -- the same ribbon of text in the narrowest column that
    ``open_note`` was cut out of for #213. Nothing it said is lost. ``summary_note``
    prints the whole of it under the same call in the Executive Summary; the Alerts
    entry names the gene, the number of fragments and which chromosomes they put the
    variants on; and ``coverage_note``'s Methodology paragraph attributes the pairing
    to the phaser. The printed call's own phenotype is in the same row's Phenotype
    cell, two columns over, so the tag here is the reads' reading, not that one.
    """
    printed = str(found.get("printed") or "").strip()
    if found.get("rewritten") and printed:
        note = f"Reads contradict {printed}"
    else:
        note = "Reads contradict this pairing"
    tag = arrangement_tag(found)
    if tag:
        note += f"; {tag}"
    if found.get("phenotype_tag"):
        note += f", {found['phenotype_tag']}"
    return note + " (see Alerts)."


def summary_note(found: Mapping[str, Any]) -> str:
    """The Executive Summary's note, under the call it questions."""
    printed = str(found.get("printed") or "").strip()
    names = [str(n) for n in (found.get("allows") or []) if n]
    remaining = _names_phrase(names) if names else ""
    if found.get("rewritten") and printed:
        text = (
            f"The reads contradict {printed}: {found.get('fragments')} fragments "
            f"covering both positions put them on {_where(str(found.get('shows')))}. "
            "Which alleles were found is not in question, only how they are paired"
        )
        if remaining:
            text += f". The printed call is the remaining possibilities {remaining}"
        if found.get("phenotype_note"):
            text += f". On that arrangement {found['phenotype_note']}"
        return text + ". See Alerts and Warnings."
    return (
        "The reads disagree with how this call splits its variants between the two "
        f"chromosomes: {found.get('fragments')} fragments covering both positions put "
        f"them on {_where(str(found.get('shows')))}. Which alleles were found is not "
        "in question, only how they are paired"
        + (f", and {arrangement_phrase(found)}" if arrangement_phrase(found) else "")
        + (
            f". On that arrangement {found['phenotype_note']}"
            if found.get("phenotype_note")
            else ""
        )
        + ". See Alerts and Warnings."
    )


def prints_remaining(row: Mapping[str, Any], remaining: Sequence[str]) -> bool:
    """Whether this approved case prints remaining possibilities as the call.

    Only HG00589's CYP2D6 ``*2/*21``, and only when the reads name two or three
    remaining diplotypes. A single remaining name would pick one call the reads
    do not uniquely support. Other contradicted calls, including NA19026's
    CYP2F1 ``*1/*2``, keep the printed pairing and the existing note.
    """
    names = [str(n) for n in remaining if n]
    if not (2 <= len(names) <= MAX_NAMES):
        return False
    if str(row.get("gene") or "").strip().upper() != "CYP2D6":
        return False
    printed = str(row.get("diplotype") or "").replace(" ", "")
    return _same(printed, "*2/*21")


def _reported(row: Mapping[str, Any]) -> bool:
    """Whether the report prints PyPGx's own call for this row: a withheld one is
    not printed, so nothing is said about its phasing."""
    return pypgx_called(row) and not was_withheld(row)


def annotate_genes(
    genes: Sequence[Any], evidence: Mapping[str, Any], pypgx_results: Any
) -> Dict[str, dict]:
    """Mark every row whose printed call is PyPGx's own and whose arrangement the
    reads contradict, in place; returns {gene: what the reads showed} for the alert."""
    contradictions = contradicted(evidence, pypgx_results)
    if not contradictions:
        return {}
    found: Dict[str, dict] = {}
    for row in genes or []:
        if not isinstance(row, dict) or not _reported(row):
            continue
        gene = str(row.get("gene") or "").strip().upper()
        detail = contradictions.get(gene)
        if not detail:
            continue
        detail = dict(detail)
        detail["allows"] = allowed_names(evidence, gene, row.get("diplotype"))
        detail["settles"] = settled_names(evidence, gene) if detail["allows"] else []
        if detail["allows"]:
            detail["phenotype_note"] = phenotype_note(
                evidence, gene, row.get("phenotype")
            )
            detail["phenotype_tag"] = phenotype_tag(
                evidence, gene, row.get("phenotype")
            )
        remaining = [str(n) for n in (detail.get("allows") or []) if n]
        detail["printed"] = str(row.get("diplotype") or "")
        detail["rewritten"] = prints_remaining(row, remaining)
        row["read_phase_conflict"] = {
            "phaser": PHASER,
            "call_note": call_note(detail),
            "note": summary_note(detail),
            **detail,
        }
        if detail["rewritten"]:
            row["diplotype_display"] = _names_phrase(remaining)
            # The haplotype components would otherwise export the ruled-out pairing.
            row["allele1"] = None
            row["allele2"] = None
        found[str(row.get("gene") or gene)] = detail
    return found


def alert(found: Mapping[str, Mapping[str, Any]]) -> Optional[str]:
    """Alerts and Warnings' entry naming each gene and what the reads showed."""
    if not found:
        return None
    items = ", ".join(
        f"{html.escape(gene)} ({detail.get('fragments')} fragments, "
        f"{html.escape(_where(str(detail.get('shows'))))})"
        for gene, detail in found.items()
    )
    return (
        f"<p>{CAUTION_SVG} <strong>The reads contradict how a call is phased:</strong> "
        f"{items}. Which chromosome each variant sits on is decided by "
        f"{PHASER}, from a reference panel rather than from these reads. Where two of "
        "a call's variants are close enough for one fragment to cover both, the reads "
        "settle it directly, and here they disagree with the call. The alleles found "
        "are not in question, only how they are paired into a diplotype, so the "
        "gene's activity may be right while the diplotype is not. "
        + (
            "Where the reads name two or three remaining arrangements for CYP2D6 "
            "*2/*21, this report prints those remaining possibilities rather than "
            "the pairing they rule out, and does not choose among them. "
            if any(detail.get("rewritten") for detail in found.values())
            else "This report prints the call unchanged and says so here. "
        )
        + "Checked on every call; where the reads do not reach two of its "
        "variants, nothing is said either way.</p>"
    )


def unreached_alternative(
    evidence: Mapping[str, Any], gene: str, printed: Any
) -> Optional[Tuple[str, List[str]]]:
    """(the one diplotype the reads leave open beside the printed call, phenotypes).

    Only where the printed call is itself one of the two the service named: an
    alternative to a call this module could not reproduce would be an alternative to
    the wrong thing, which is worse than silence.
    """
    entry = ((evidence.get("names") or {}).get(gene)) or {}
    open_names = [str(name) for name in (entry.get("open") or [])]
    if len(open_names) != 2:
        return None
    shown = str(printed or "").replace(" ", "")
    if not any(_same(name, shown) for name in open_names):
        return None
    others = [name for name in open_names if not _same(name, shown)]
    if len(others) != 1:
        return None
    phenotypes = [str(p) for p in (entry.get("phenotypes") or [])]
    if len(phenotypes) != len(open_names):
        phenotypes = []
    else:
        by_name = dict(zip(open_names, phenotypes))
        mine = next(by_name[n] for n in open_names if _same(n, shown))
        theirs = by_name[others[0]]
        phenotypes = [mine, theirs] if mine != theirs else []
    return others[0], phenotypes


def open_note(alternative: str, phenotypes: Sequence[str] = ()) -> str:
    """The line beside a call whose arrangement no fragment reaches.

    One sentence, because it prints inside the gene table's narrowest column: at 19%
    of the width the longer wording stood 21 lines tall against a four-line row, on
    about three rows of every report. Nothing is lost by cutting it, because every
    clause removed is still said where it has room. ``coverage_note``'s Methodology
    paragraph attributes the pairing to the phaser ("phases against a reference panel
    and not against this sample's reads") and carries the reassurance ("not a doubt
    about which alleles were found, only about how they are placed"); the printed
    call's own phenotype is in the same row's Phenotype cell, so only the
    alternative's is named here.
    """
    note = f"Reads cannot check this pairing; the other reading is {alternative}"
    if len(phenotypes) == 2:
        note += f", {phenotypes[1]}"
    return note + "."


def annotate_open(genes: Sequence[Any], evidence: Mapping[str, Any]) -> Dict[str, dict]:
    """Mark every row whose printed call is PyPGx's own, whose arrangement no fragment
    reaches, and for which exactly one alternative exists; returns {gene: detail}.

    Takes no ``pypgx_results``: unlike ``annotate_genes`` it asks nothing of what the
    call asserts, only what the service already named.

    Left alone where ``annotate_genes`` already marked a contradiction: a note built
    from evidence beats one built from its absence, and two notes on one call would
    say the reads both did and did not reach it.
    """
    found: Dict[str, dict] = {}
    for row in genes or []:
        if not isinstance(row, dict) or not _reported(row):
            continue
        if row.get("read_phase_conflict"):
            continue
        gene = str(row.get("gene") or "").strip().upper()
        if not gene:
            continue
        answer = unreached_alternative(evidence, gene, row.get("diplotype"))
        if not answer:
            continue
        alternative, phenotypes = answer
        detail = {
            "phaser": PHASER,
            "alternative": alternative,
            "phenotypes": phenotypes,
            "call_note": open_note(alternative, phenotypes),
        }
        row["read_phase_open"] = detail
        found[str(row.get("gene") or gene)] = detail
    return found


#: The genes docker/pypgx/read_phase.py names no haplotype for (its NAMING_UNFAITHFUL):
#: naming one from its own variants did not reproduce what PyPGx printed, so the
#: service names no alternative and annotate_open has nothing to print. Copied rather
#: than imported, because the service runs in the pypgx image;
#: tests/test_read_phase_unnamed.py holds the two lists equal.
UNNAMED = frozenset({"CYP1A2", "CYP2A6", "CYP2E1", "POR", "SLC22A2", "SLCO1B1"})


def unnamed_note() -> str:
    """The line beside a call whose arrangement no fragment reaches, in a gene whose
    other reading cannot be named.

    The same first clause as ``open_note``, for the same fact, and as short, for the
    same column. What it leaves out is said in the Methodology paragraph.
    """
    return "Reads cannot check this pairing; the other reading cannot be named here."


def annotate_unnamed(
    genes: Sequence[Any], evidence: Mapping[str, Any], pypgx_results: Any
) -> Dict[str, dict]:
    """Mark the calls ``annotate_open`` must stay silent on; returns {gene: detail}.

    For the genes in UNNAMED the service names no alternative, because the name would
    disagree with the caller. That left these calls with no note at all, though the
    fact behind the note does not depend on the name: the call places two heterozygous
    variants on different chromosomes and no fragment covers both, so the pairing is
    the phaser's alone. That fact is said; the name is not.

    The same shape ``annotate_open`` speaks for, so the two read alike: a call of
    PyPGx's own, exactly two placed variants (one pairing, one alternative), and no
    pair of them the reads decided. Where the reads decided one, ``annotate_genes``
    has the better answer, built from evidence.
    """
    if str(evidence.get("status")) != "done":
        return {}
    decided = {
        frozenset((str(row.get("a")), str(row.get("b"))))
        for row in evidence.get("pairs") or []
        if isinstance(row, Mapping) and row.get("shows") in ("cis", "trans")
    }
    found: Dict[str, dict] = {}
    for row in genes or []:
        if not isinstance(row, dict) or not _reported(row):
            continue
        if row.get("read_phase_conflict") or row.get("read_phase_open"):
            continue
        gene = str(row.get("gene") or "").strip().upper()
        if gene not in UNNAMED:
            continue
        says = asserted(pypgx_results, gene)
        if len(says) != 1 or set(says) & decided:
            continue
        detail = {
            "phaser": PHASER,
            "alternative": None,
            "phenotypes": [],
            "call_note": unnamed_note(),
        }
        row["read_phase_open"] = detail
        found[str(row.get("gene") or gene)] = detail
    return found


def coverage(
    genes: Sequence[Any], evidence: Mapping[str, Any], pypgx_results: Any
) -> Optional[Dict[str, int]]:
    """How many printed calls assert an arrangement, and how many the reads reach.

    ``contradicted`` is rare by construction, so on its own it leaves a reader told
    nothing at all about phase for the 59 of 61 GeT-RM genomes that have no
    contradiction: not that the check ran, and not how much of it the reads could
    reach. Measured over those genomes, well under half of the calls placing two
    heterozygous variants had a pair close enough for one fragment to cover both. For
    the rest these reads cannot check the arrangement either way, which is a fact
    about what short fragments can span and not a doubt about the call.

    Counted over the rows the report prints PyPGx's own call for, since a count that
    included calls the reader cannot see would describe a different report.
    """
    if str(evidence.get("status")) != "done":
        return None
    decided: Dict[str, List[Tuple[frozenset, str]]] = {}
    for row in evidence.get("pairs") or []:
        if not isinstance(row, Mapping):
            continue
        shows = row.get("shows")
        gene = str(row.get("gene") or "").strip().upper()
        if shows not in ("cis", "trans") or not gene:
            continue
        decided.setdefault(gene, []).append(
            (frozenset((str(row.get("a")), str(row.get("b")))), str(shows))
        )

    counts = {"asserting": 0, "agree": 0, "conflict": 0, "unchecked": 0}
    for entry in genes or []:
        if not isinstance(entry, dict) or not _reported(entry):
            continue
        gene = str(entry.get("gene") or "").strip().upper()
        if not gene:
            continue
        says = asserted(pypgx_results, gene)
        if not says:
            continue
        counts["asserting"] += 1
        seen = [(pair, shows) for pair, shows in decided.get(gene, ()) if pair in says]
        if not seen:
            counts["unchecked"] += 1
        elif any(says[pair] != shows for pair, shows in seen):
            counts["conflict"] += 1
        else:
            counts["agree"] += 1
    return counts if counts["asserting"] else None


def _calls(n: int) -> str:
    return "1 call" if n == 1 else f"{n} calls"


def coverage_note(
    counts: Optional[Mapping[str, int]], unnamed: Sequence[str] = ()
) -> Optional[str]:
    """The Methodology paragraph: what the reads settled about phase, and what they
    could not reach.

    ``unnamed`` is the genes ``annotate_unnamed`` marked: their note says the pairing
    is unchecked without naming the other reading, and this paragraph says why.

    Counts, not a confidence: how many fragments stand behind an arrangement is a
    measurement, and "no fragment covers both positions" is the most useful thing this
    check can tell a reader about the calls it cannot speak for. A rating would have
    to be calibrated against a truth set large enough to separate our error from the
    reference's own uncertainty, and the one available cannot do that.
    """
    if not counts or not counts.get("asserting"):
        return None
    asserting = int(counts["asserting"])
    agree = int(counts.get("agree") or 0)
    conflict = int(counts.get("conflict") or 0)
    unchecked = int(counts.get("unchecked") or 0)
    checked = agree + conflict

    out = [
        "<p class='run-provenance'>Where a call places two of its heterozygous "
        f"variants on particular chromosomes, that pairing comes from {PHASER}, which "
        "phases against a reference panel and not against this sample's reads. "
        f"{_calls(asserting).capitalize()} here "
        f"{'asserts' if asserting == 1 else 'assert'} such an arrangement. "
    ]
    if checked and not conflict:
        # "contradict it in 0" is how a counter talks, not how a report reads.
        if checked != asserting:
            where = _calls(checked)
        else:
            where = "it" if asserting == 1 else "all of them"
        out.append(
            f"The reads cover both positions for {where}, and agree with the call "
            f"{'in every one' if checked > 1 else 'there'}. "
        )
    elif checked:
        out.append(
            f"The reads cover both positions for {_calls(checked)}: they agree with "
            f"the call in {agree} and contradict it in {conflict}. "
        )
    if unchecked and checked:
        out.append(
            f"For the other {_calls(unchecked)}, no fragment covers two of the "
            "call's variants, so these reads neither confirm nor contradict how it "
            "is paired. "
        )
    elif unchecked:
        # Every one of them is out of reach, so naming the count again only repeats
        # the sentence before it.
        out.append(
            ("The reads do not reach it: " if asserting == 1 else "The reads reach ")
            + ("" if asserting == 1 else "none of them: ")
            + "no fragment covers two of the call's variants, so they neither "
            "confirm nor contradict how it is paired. "
        )
    if unchecked:
        out.append(
            "A pairing the reads cannot reach is not a doubt about which alleles "
            "were found, only about how they are placed. "
        )
    genes = sorted({html.escape(str(g)) for g in unnamed if str(g).strip()})
    if genes:
        listed = (
            genes[0] if len(genes) == 1 else ", ".join(genes[:-1]) + " and " + genes[-1]
        )
        out.append(
            f"For {listed} the other pairing is not named: naming a haplotype from "
            "its own variants does not reproduce PyPGx's names for "
            f"{'this gene' if len(genes) == 1 else 'these genes'}, and a name that "
            "disagrees with the caller would mislead more than none. "
        )
    return "".join(out).rstrip() + "</p>"
