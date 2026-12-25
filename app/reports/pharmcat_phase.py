"""What else the same genotypes could have been called, for a call PharmCAT made.

PharmCAT is handed an unphased VCF. Where a gene has two or more heterozygous positions
among the ones its allele definitions are written over, which chromosome each variant
sits on decides what the diplotype is called, and nothing in the file says. PharmCAT
reports this itself, per gene: ``phased`` is false for every call this pipeline produces,
and ``effectivelyPhased`` is false for the calls where phase could have changed the
answer -- 169 of the 1,159 calls its matcher made over the 61 GeT-RM genomes. It then
prints the diplotype its definitions explain most specifically, which is a choice, not a
reading.

Most of those it says something about. 26 it could not resolve at all and printed as
alternatives, which the report already shows (``app/pharmcat/report_json.py``'s
``unresolved_call`` joins them with "or"), and for others it raises an ``ambiguity``
message -- "The assigned genotype is ``*1/*6``; however, ``*4/*9`` cannot be ruled out".
**Where PharmCAT has said it, this module does not say it again**: a second copy is
the mistake #226 fixed for the rarity alert. ``place_warnings`` puts PharmCAT's own
sentence where this one goes, beside the call, so the reader meets the qualification in
one place whichever of the two wrote it; it is PharmCAT's text, unabridged and named as
PharmCAT's.

What is left is the calls PharmCAT prints as one answer and says nothing about. Over the
61 GeT-RM genomes this module can name another reading for 82 of them, and PharmCAT's own
message already names the same one for 68. **So this speaks for 14 -- 0.23 per report**:
NAT2 5, SLCO1B1 2, NUDT15 2, TPMT 2, UGT1A1 2, G6PD 1. Small, and worth having: NA18526's
NUDT15 ``*1/*3`` (Intermediate Metabolizer) reads just as well as ``*3/*6``, which is a
Poor Metabolizer and a different thiopurine dose, and nothing in the report said so.

``app/reports/read_phase.py`` does the same job for the calls PyPGx makes, from the reads;
its module docstring states why it stops where it does -- "for a gene the report prints
PharmCAT's call for, PyPGx's arrangement is not the printed one". This is that gap, and
it is the larger half: CYP2C19, CYP2B6, DPYD, SLCO1B1, TPMT and UGT1A1 are all PharmCAT's
to call.

What the reads show
-------------------

An alignment run already holds read evidence: ``read_phase.json``, the fragments counted
by ``docker/pypgx/read_phase.py`` over pairs of positions PyPGx defines its alleles at.
Where one of those pairs is two of this call's heterozygous positions, and the lane's own
thresholds say it is decided, the arrangements the reads rule out are dropped. Every one
left being the printed call, the reads agree with it; none being it, they contradict it;
a mix is no answer. That is said beside the call, PharmCAT's own warning or not -- the
reads answer the question the warning asks -- and the printed call is left alone. A
position is matched only where PharmCAT read its reference allele and that one variant:
two variants at one position (UGT1A1 ``*28`` with ``*36``) are not a phasing question.

How a chromosome is named
-------------------------

From PharmCAT's own allele definitions, published out of its jar by
``docker/pharmcat/definitions.py``: every named allele with the base each of the gene's
positions must carry for it to fit, and every diplotype's phenotype. Three rules, each of
which a first attempt got wrong and the GeT-RM runs corrected:

- **A definition can ask for an ambiguity code.** CYP2C19 ``*2`` wants ``R`` -- A or G --
  at chr10:94775507, so comparing bases literally rejects every ``*2`` there is.
- **A position that was not read neither fits nor fails.** NUDT15 ``*5`` is defined by one
  position; in HG00277 that position has no call, so ``*5`` cannot be ruled out -- yet
  PharmCAT printed ``*6``, whose defining variant was actually seen.
- **So an allele's score is its evidence, not its definition**: how many of the positions
  it is specified at were read and match. That is what makes ``*6`` (1) beat ``*5`` (0)
  above, and why PharmCAT's own ``matchScore`` for ``*1/*6`` there is 20 and not 21 --
  ``*1`` is specified at 20 positions and 19 of them were read.

Measured over the 61 GeT-RM genomes with PharmCAT 3.4.0: of the 1,132 two-allele calls its
matcher made, this names the same diplotype PharmCAT printed, as the best-scoring
arrangement, for **1,078 (95.2%)**, and arrives at PharmCAT's own ``matchScore`` for 1,055
of those. Reproducing the printed call is what licenses naming the other one, so the other
54 say nothing at all -- the same rule ``read_phase.unreached_alternative`` applies, for
the same reason: an alternative to a call this module could not reproduce would be an
alternative to the wrong thing.

Of the 82 readings it can name, 42 would be a different phenotype -- UGT1A1 25, SLCO1B1 9,
TPMT 4, NAT2 2, CYP2B6 1, NUDT15 1 -- and 42 rest on two positions within one sequencing
fragment, so reads could settle them. The lane counts only the positions PyPGx's own table
lists, so a pair outside it stays unread.

Which channel
-------------

A note beside the call, and a Methodology paragraph counting them. Not an alert: a
definition's other reading contradicts nothing, which is the distinction Alerts and
Warnings carries (see ``generator.py``'s channel docstring and
``read_phase.annotate_open``, which also writes only a call note). Reads that contradict
a call are a note here too, marked, and also one entry under Alerts and Warnings
(``alert``), as a PyPGx contradiction is. The call note names the
alternative and its phenotype where that differs; the paragraph carries the reassurance
that which alleles were found is not in question, only how they are paired.

One slot, two possible authors. A call whose pairing is in question carries one line
about the question: PharmCAT's own sentence where PharmCAT raised one (68 of the 82),
this module's where it did not (14). Both render through ``call_notes`` in
``templates/_pypgx_evidence.html``; PharmCAT's is prefixed with its name, because beside
the call is where this report speaks in its own voice and a quotation there has to say
whose it is. ``templates/_pharmcat_messages.html`` skips what was placed, so the list
under the gene table does not repeat it. Where the reads decide the pairing, their line
takes this report's place, and follows PharmCAT's where PharmCAT wrote one.
"""

from __future__ import annotations

import gzip
import html
import json
import logging
import os
from pathlib import Path
from typing import (
    Any,
    Collection,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from app.pharmcat.pharmcat_messages import is_ambiguity
from app.pharmcat.report_json import iter_gene_blocks
from app.reports.copy_number import pharmcat_called
from app.reports.marks import CAUTION_SVG

logger = logging.getLogger(__name__)

#: Where ``docker/pharmcat/definitions.py`` publishes the digest. Both containers mount
#: the same ``./data``, so the app reads the file the pharmcat service wrote.
DIGEST = Path(
    os.getenv("PHARMCAT_DEFINITIONS", "/data/pharmcat/allele-definitions.json.gz")
)

#: The digest shape this module understands; ``definitions.py`` writes the same number.
FORMAT = 1

#: bp apart within which one 2x150 fragment can carry both positions, as
#: ``docker/pypgx/read_phase.py`` counts them. Only used to say whether reads could ever
#: settle an arrangement; what reads did show comes from that lane's own verdict.
REACH = 1000

#: 2^(n-1) arrangements are enumerated, so this is 32 for a gene with six heterozygous
#: positions. Past it the question is not asked: every such call in the GeT-RM set is
#: DPYD's or RYR1's, which PharmCAT reports as separate haplotypes anyway.
MAX_HETS = 6

#: Up to this many alternatives are named one by one; past it they are counted.
MAX_NAMES = 2

#: IUPAC ambiguity codes, as the definitions use them for a position an allele accepts
#: either base at.
IUPAC = {
    "R": frozenset("AG"),
    "Y": frozenset("CT"),
    "S": frozenset("GC"),
    "W": frozenset("AT"),
    "K": frozenset("GT"),
    "M": frozenset("AC"),
    "B": frozenset("CGT"),
    "D": frozenset("AGT"),
    "H": frozenset("ACT"),
    "V": frozenset("ACG"),
    "N": frozenset("ACGT"),
}

Locus = Tuple[Any, Any]

_cache: Dict[Tuple[str, int, int], Optional[Dict[str, Any]]] = {}


def accepts(requirement: Any, base: Any) -> bool:
    """Whether a definition's requirement is met by the base that was read."""
    if not isinstance(requirement, str) or not isinstance(base, str):
        return False
    if requirement == base:
        return True
    # "AGGAGTC or AGGAGTCGGAGTC": NUDT15 *3 takes the 6 bp repeat in either state.
    if " or " in requirement:
        return base in [part.strip() for part in requirement.split(" or ")]
    if len(requirement) == 1 and len(base) == 1:
        return base in IUPAC.get(requirement, frozenset())
    return False


def digest(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """The published definitions, or None where none have been published.

    Cached on the file's size and modification time, so a rebuilt digest is picked up
    without restarting and a render never pays for the 5 MB of JSON twice.
    """
    target = Path(path or DIGEST)
    try:
        stat = target.stat()
    except OSError:
        return None
    key = (str(target), stat.st_mtime_ns, stat.st_size)
    if key in _cache:
        return _cache[key]
    data: Optional[Dict[str, Any]] = None
    try:
        with gzip.open(target, "rt", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, Mapping) and loaded.get("format") == FORMAT:
            data = dict(loaded)
        else:
            logger.warning("%s is not a digest this release reads", target)
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s: %s", target, exc)
    _cache.clear()  # one file, one entry: the old mtime's copy is dead weight
    _cache[key] = data
    return data


class Definition:
    """One gene's allele definitions, as the digest carries them."""

    def __init__(self, entry: Mapping[str, Any]) -> None:
        self.version = entry.get("version")
        self.loci: List[Locus] = [
            (locus.get("c"), locus.get("p"))
            for locus in entry.get("loci") or []
            if isinstance(locus, Mapping)
        ]
        self.rsids: Dict[Locus, Optional[str]] = {
            (locus.get("c"), locus.get("p")): locus.get("r")
            for locus in entry.get("loci") or []
            if isinstance(locus, Mapping)
        }
        self.alleles: List[Tuple[str, Dict[int, str]]] = []
        for allele in entry.get("alleles") or []:
            if not isinstance(allele, Mapping) or not allele.get("n"):
                continue
            wants = allele.get("w")
            if not isinstance(wants, Mapping):
                continue
            needs: Dict[int, str] = {}
            for index, base in wants.items():
                try:
                    needs[int(index)] = base
                except (TypeError, ValueError):
                    continue
            self.alleles.append((str(allele["n"]), needs))
        self.phenotypes: Mapping[str, str] = entry.get("phenotypes") or {}
        #: Where each allele sits in the definitions, which is the order PharmCAT
        #: itself prints a diplotype in: *3B before *3C, *1 before *80+*28. Without
        #: it the two names come out in the order the VCF happens to write its
        #: bases, and "*28/*80" beside a printed "*1/*80+*28" reads as a third thing.
        self.order: Dict[str, int] = {
            allele: index for index, (allele, _) in enumerate(self.alleles)
        }

    def name(self, carried: Sequence[Optional[str]]) -> Tuple[Optional[str], int]:
        """The allele this chromosome is called, and the evidence behind that name.

        Ties go to the allele the definitions list first, which is PharmCAT's own
        order: CYP4F2 ``*3`` before ``*17``, both defined by one position.
        """
        best: Optional[str] = None
        best_score = -1
        for allele, needs in self.alleles:
            score = 0
            for index, requirement in needs.items():
                if index >= len(carried):
                    continue
                base = carried[index]
                if base is None:
                    continue  # not read: no evidence either way
                if not accepts(requirement, base):
                    score = -1
                    break
                score += 1
            if score > best_score:
                best, best_score = allele, score
        return best, max(best_score, 0)

    def phenotype(self, left: str, right: str) -> Optional[str]:
        """The phenotype PharmCAT's own table gives this pair of alleles."""
        return self.phenotypes.get("/".join(sorted([left, right])))


def read_bases(gene: Mapping[str, Any]) -> Dict[Locus, List[str]]:
    """(chromosome, position) -> the two bases read there, for the positions with a call.

    A position with no call is left out, which is how it becomes "not read" above: it is
    evidence neither for nor against any allele defined over it.
    """
    out: Dict[Locus, List[str]] = {}
    for variant in gene.get("variants") or []:
        if not isinstance(variant, Mapping):
            continue
        call = variant.get("call")
        if not isinstance(call, str):
            continue
        bases = [base.strip() for base in call.replace("|", "/").split("/")]
        if len(bases) != 2 or any(base in ("", ".") for base in bases):
            continue
        out[(variant.get("chromosome"), variant.get("position"))] = bases
    return out


def _chromosome(
    definition: Definition,
    read: Mapping[Locus, List[str]],
    assignment: Mapping[Locus, str],
) -> List[Optional[str]]:
    """The base one chromosome carries at each of the gene's positions, None if unread.

    A homozygous position is on both chromosomes, which is why it is not an arrangement
    question and why leaving it out would make every allele defined over it unfittable.
    """
    out: List[Optional[str]] = []
    for locus in definition.loci:
        bases = read.get(locus)
        if not bases:
            out.append(None)
        elif bases[0] == bases[1]:
            out.append(bases[0])
        else:
            out.append(assignment.get(locus))
    return out


def _heterozygous(
    definition: Definition, read: Mapping[Locus, List[str]]
) -> List[Locus]:
    """The positions whose two bases differ, which are the ones there is a choice about."""
    return [locus for locus in definition.loci if len(set(read.get(locus) or [])) == 2]


def _splits(
    read: Mapping[Locus, List[str]], hets: Sequence[Locus]
) -> Iterator[Tuple[Dict[Locus, str], Dict[Locus, str]]]:
    """Each way the heterozygous positions split over two chromosomes: what one
    carries at each position, and what the other does."""
    first, rest = hets[0], hets[1:]
    for mask in range(1 << len(rest)):
        one = {first: read[first][0]}
        for index, locus in enumerate(rest):
            one[locus] = read[locus][mask >> index & 1]
        other = {
            locus: next(base for base in read[locus] if base != carried)
            for locus, carried in one.items()
        }
        yield one, other


def _named(
    definition: Definition,
    read: Mapping[Locus, List[str]],
    one: Mapping[Locus, str],
    other: Mapping[Locus, str],
) -> Optional[Dict[str, Any]]:
    """The diplotype one split is called, or None where a chromosome has no name."""
    left, left_score = definition.name(_chromosome(definition, read, one))
    right, right_score = definition.name(_chromosome(definition, read, other))
    if left is None or right is None:
        return None
    first_name, second_name = sorted(
        (left, right), key=lambda allele: definition.order.get(allele, 0)
    )
    return {
        "names": frozenset({left, right}),
        "shown": f"{first_name}/{second_name}",
        "score": left_score + right_score,
        "phenotype": definition.phenotype(left, right),
    }


def arrangements(
    definition: Definition, gene: Mapping[str, Any]
) -> Tuple[List[Dict[str, Any]], List[Locus]]:
    """Every way this gene's heterozygous positions split over two chromosomes, named.

    Returns the arrangements that name both chromosomes -- one that cannot is not a
    diplotype PharmCAT would have considered -- and the heterozygous positions.
    """
    read = read_bases(gene)
    hets = _heterozygous(definition, read)
    if not hets or len(hets) > MAX_HETS:
        return [], hets
    found = [_named(definition, read, one, other) for one, other in _splits(read, hets)]
    return [entry for entry in found if entry is not None], hets


def _contig(name: Any) -> str:
    """A chromosome without UCSC's prefix, which read_phase.json's names leave off."""
    text = str(name)
    return text[3:] if text.startswith("chr") else text


def _minimal(reference: str, alternate: str) -> Tuple[str, str]:
    """One variant however long it is spelled: the tail the two share is trimmed.
    PharmCAT writes UGT1A1 *28 as CAT to CATAT, PyPGx as C to CAT."""
    while len(reference) > 1 and len(alternate) > 1 and reference[-1] == alternate[-1]:
        reference, alternate = reference[:-1], alternate[:-1]
    return reference, alternate


def _carried(
    variant: Any,
    read: Mapping[Locus, List[str]],
    hets: Sequence[Locus],
    references: Mapping[Locus, Any],
) -> Optional[Tuple[Locus, str]]:
    """(position, the base PharmCAT read there) for a variant as read_phase.json names
    one ("2-233760233-C-CAT"), or None.

    Only where the two bases read there are the reference allele and this variant. The
    reference matters: CAT/CATAT holds the two sequences of the *36 deletion too, and a
    position carrying two variants stands for neither.
    """
    parts = str(variant).split("-")
    if len(parts) != 4:
        return None
    contig, position, ref, alt = parts
    for locus in hets:
        if _contig(locus[0]) != _contig(contig) or str(locus[1]) != position:
            continue
        reference = references.get(locus)
        if reference not in read[locus]:
            return None
        base = next(base for base in read[locus] if base != reference)
        if _minimal(reference, base) == _minimal(ref, alt):
            return locus, base
    return None


def _shown_by_reads(
    definition: Definition,
    gene: Mapping[str, Any],
    symbol: str,
    printed: frozenset,
    reads: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """What the run's reads show about one call's pairing, or None where
    read_phase.json counted no pair of this call's positions.

    ``shows`` is "agrees" where every split the decided pairs allow is the printed call,
    "contradicts" (with ``readings``, empty where one has no name) where none is, and
    None where they do not settle it: too few fragments, pairs that disagree (the lane's
    own thresholds leave ``shows`` empty), or the printed call left among others. For
    the last, ``allowed`` holds the readings still possible.
    """
    if not reads or reads.get("status") != "done":
        return None
    read = read_bases(gene)
    hets = _heterozygous(definition, read)
    references = {
        (variant.get("chromosome"), variant.get("position")): (
            variant.get("referenceAllele") or variant.get("wildtypeAllele")
        )
        for variant in gene.get("variants") or []
        if isinstance(variant, Mapping)
    }
    counted, decided = False, []
    for row in reads.get("pairs") or []:
        if (
            not isinstance(row, Mapping)
            or str(row.get("gene") or "").upper() != symbol.upper()
        ):
            continue
        first = _carried(row.get("a"), read, hets, references)
        second = _carried(row.get("b"), read, hets, references)
        if not (first and second and first[0] != second[0]):
            continue
        counted = True
        if row.get("shows") in ("cis", "trans"):
            decided.append((first, second, row["shows"] == "cis"))
    if not counted:
        return None
    unsettled: Dict[str, Any] = {"shows": None, "readings": [], "allowed": None}
    if not decided:
        return unsettled
    allowed = [
        _named(definition, read, one, other)
        for one, other in _splits(read, hets)
        if all(
            ((one[a] == x) == (one[b] == y)) == cis for (a, x), (b, y), cis in decided
        )
    ]
    if not allowed:  # the pairs disagree among themselves
        return unsettled
    is_printed = [entry is not None and entry["names"] == printed for entry in allowed]
    if all(is_printed):
        return {"shows": "agrees", "readings": [], "allowed": None}
    if any(is_printed):
        return dict(unsettled, allowed={entry["names"] for entry in allowed if entry})
    readings = {}
    if all(entry is not None for entry in allowed):
        readings = {
            entry["names"]: {
                "diplotype": entry["shown"],
                "phenotype": entry["phenotype"],
            }
            for entry in allowed
        }
    return {
        "shows": "contradicts",
        "readings": list(readings.values()),
        "allowed": None,
    }


def pharmcat_warned(gene: Mapping[str, Any]) -> bool:
    """Whether PharmCAT itself said this call's arrangement is not the only reading.

    Over the 61 GeT-RM genomes it says so for 68 of the 82 calls this module can name
    an alternative for, naming the same alternative in every one of the 68. The 14 it
    is silent about are what is left for this module to say: NAT2 5, SLCO1B1 2,
    NUDT15 2, TPMT 2, UGT1A1 2, G6PD 1.

    ``AMBIGUITY``/``is_ambiguity`` live in ``app/pharmcat/pharmcat_messages.py``, which
    owns PharmCAT's messages; ``place_warnings`` uses the same predicate on the entries
    that module put on the rows, so the two halves can never disagree about which
    message this is.
    """
    return any(
        isinstance(message, Mapping) and is_ambiguity(message)
        for message in gene.get("messages") or []
    )


def _printed(gene: Mapping[str, Any]) -> Optional[Tuple[str, str, Optional[str]]]:
    """The one diplotype PharmCAT printed for this gene, with its phenotype.

    None where it printed several (the report already shows those as "or"), or where the
    call is a list of haplotypes rather than a diplotype, which is how PharmCAT reports
    DPYD and RYR1.
    """
    candidates = gene.get("sourceDiplotypes")
    if not isinstance(candidates, Sequence) or len(candidates) != 1:
        return None
    source = candidates[0]
    if not isinstance(source, Mapping):
        return None
    first = (source.get("allele1") or {}).get("name")
    second = (source.get("allele2") or {}).get("name")
    if not first or not second:
        return None
    phenotypes = source.get("phenotypes") or []
    phenotype = str(phenotypes[0]) if phenotypes else None
    return str(first), str(second), phenotype


def unmeasured(
    report: Optional[Mapping[str, Any]],
    path: Optional[Path] = None,
    reads: Optional[Mapping[str, Any]] = None,
    hidden: Collection[str] = (),
) -> Dict[str, Any]:
    """Every call PharmCAT made that rests on an arrangement the file did not settle.

    ``{"status": ..., "genes": {gene: finding}, "reads": {gene: verdict}, "counts":
    {...}}``. "genes" leaves out what PharmCAT warned about itself; "reads" does not,
    and holds the calls the run's read_phase.json decides. "none" where no definitions
    have been published or the report carries no genes of PharmCAT's own. ``hidden``:
    genes whose call the report does not print (withheld), left out of everything.
    """
    genes = (report or {}).get("genes")
    if not isinstance(genes, Mapping):
        return {"status": "none"}
    published = digest(path)
    if not published:
        return {"status": "none", "reason": "no allele definitions are published"}
    definitions = published.get("genes") or {}
    cache: Dict[str, Optional[Definition]] = {}
    found: Dict[str, Any] = {}
    verdicts: Dict[str, Any] = {}
    counts = {
        "calls": 0,
        "unphased": 0,
        "pharmcat_warned": 0,
        "named": 0,
        "within_reach": 0,
        "differs": 0,
        # Calls this module could not check, which must not read as having no other
        # reading.
        "unchecked": 0,
    }
    # Both report shapes, through the one walker that knows them: PharmCAT 3.x writes
    # genes -> symbol, 2.x wrote genes -> {CPIC|DPWG|FDA} -> symbol, and a gene in the
    # older shape appears under each guideline source that annotates it with the same
    # block, so the first of them answers for it.
    counted = set()
    for block in iter_gene_blocks(genes):
        symbol, gene = block.gene_symbol, block.gene_data
        if symbol in counted or block.call_source != "MATCHER":
            continue
        if str(symbol).upper() in hidden:
            continue
        counted.add(symbol)  # before any count: the payload is the same under each
        printed = _printed(gene)
        if printed is None:
            continue
        counts["calls"] += 1
        if gene.get("phased") or gene.get("effectivelyPhased"):
            continue
        counts["unphased"] += 1
        # PharmCAT has already named the other reading there, and the report prints
        # its messages under the call: 68 of the 82 in the GeT-RM set. Only what the
        # reads show is left to say.
        warned = pharmcat_warned(gene)
        if warned:
            counts["pharmcat_warned"] += 1
        if symbol not in cache:
            entry = definitions.get(symbol)
            cache[symbol] = Definition(entry) if isinstance(entry, Mapping) else None
        definition = cache[symbol]
        if definition is None:
            counts["unchecked"] += not warned
            continue
        first, second, phenotype = printed
        candidates, hets = arrangements(definition, gene)
        if len(hets) < 2:  # one arrangement, so no other reading
            continue
        if not candidates:
            counts["unchecked"] += not warned
            continue
        top = max(candidate["score"] for candidate in candidates)
        printed_names = frozenset({first, second})
        # Reproducing PharmCAT's own call, as the best-scoring arrangement, is the
        # license to name another one. Without it this says nothing.
        if not any(
            candidate["names"] == printed_names and candidate["score"] == top
            for candidate in candidates
        ):
            counts["unchecked"] += not warned
            continue
        # Keyed on the pair of names, not on the text: with three heterozygous
        # positions two splits can name the same two alleles in either order, and
        # "*4/*46" beside "*46/*4" would read as two readings where there is one.
        others: List[Dict[str, Any]] = []
        names_of: List[frozenset] = []
        pairs = {printed_names}
        for candidate in candidates:
            if candidate["names"] in pairs:
                continue
            pairs.add(candidate["names"])
            names_of.append(candidate["names"])
            others.append(
                {"diplotype": candidate["shown"], "phenotype": candidate["phenotype"]}
            )
        if not others:
            continue
        shown = _shown_by_reads(definition, gene, str(symbol), printed_names, reads)
        if shown and shown["shows"]:
            verdicts[str(symbol)] = {
                "printed": f"{first}/{second}",
                "phenotype": phenotype,
                "shows": shown["shows"],
                "alternatives": others,
                "readings": shown["readings"],
            }
        if warned:
            continue
        if shown and shown["allowed"] is not None:
            # What the reads ruled out is not offered.
            others = [
                other
                for other, names in zip(others, names_of)
                if names in shown["allowed"]
            ]
            if not others:  # only a split with no name is left
                counts["unchecked"] += 1
                continue
        positions = sorted(position for _, position in hets)
        closest = min(
            second_position - first_position
            for first_position, second_position in zip(positions, positions[1:])
        )
        differs = [
            other
            for other in others
            if other["phenotype"] and phenotype and other["phenotype"] != phenotype
        ]
        counts["named"] += 1
        # Only a pair the reads were not asked about is one they could settle.
        within = closest <= REACH and shown is None
        if within:
            counts["within_reach"] += 1
        if differs:
            counts["differs"] += 1
        found[str(symbol)] = {
            "printed": f"{first}/{second}",
            "phenotype": phenotype,
            "alternatives": others,
            "positions": [
                {
                    "chromosome": chromosome,
                    "position": position,
                    "rsid": definition.rsids.get((chromosome, position)),
                }
                for chromosome, position in hets
            ],
            "closest": closest,
            "within_reach": within,
            "reads_unsettled": bool(shown) and not shown["shows"],
            "definitions": definition.version,
        }
    counts["pharmcat_version"] = published.get("pharmcat_version") or ""
    return {"status": "done", "genes": found, "reads": verdicts, "counts": counts}


def _phrase(alternatives: Sequence[Mapping[str, Any]]) -> str:
    """ "*3B/*3C", or "*1/*2 or *35/*17", or "3 other readings"."""
    names = [str(alternative.get("diplotype")) for alternative in alternatives]
    if len(names) > MAX_NAMES:
        return f"{len(names)} other readings"
    if len(names) == 1:
        return names[0]
    return " or ".join(names)


def call_note(finding: Mapping[str, Any]) -> str:
    """The line beside the call, in one short sentence.

    It prints in the gene table's Diplotype column, 19% of the table's width, which is
    what ``read_phase.open_note`` was cut down to fit (#213). So the phenotype is named
    only where it differs from the printed call's -- that one is in the same row's
    Phenotype cell, two columns over -- and the rest of what there is to say is in the
    Methodology paragraph ``coverage_note`` writes.
    """
    alternatives = finding.get("alternatives") or []
    lead = (
        "Reads do not settle this pairing"
        if finding.get("reads_unsettled")
        else "Pairing not measured"
    )
    if len(alternatives) > MAX_NAMES:
        return f"{lead}; {len(alternatives)} other readings are possible."
    note = f"{lead}; the other reading is {_phrase(alternatives)}"
    if len(alternatives) == 1:
        phenotype = alternatives[0].get("phenotype")
        if phenotype and phenotype != finding.get("phenotype"):
            note += f", {phenotype}"
    return note + "."


def reads_note(verdict: Mapping[str, Any]) -> str:
    """The line beside a call whose pairing the run's reads decide."""
    if verdict.get("shows") == "agrees":
        ruled_out = _phrase(verdict.get("alternatives") or [])
        return f"Reads agree with this pairing; they rule out {ruled_out}."
    note = "Reads contradict this pairing"
    readings = verdict.get("readings") or []
    if 0 < len(readings) <= MAX_NAMES:
        phenotypes = [reading.get("phenotype") for reading in readings]
        printed = verdict.get("phenotype")
        if len(set(phenotypes)) == 1:
            note += f"; they read {_phrase(readings)}"
            if phenotypes[0] and printed:
                same = phenotypes[0] == printed
                note += ", same phenotype" if same else f", {phenotypes[0]}"
        else:
            note += "; they read " + ", or ".join(
                ", ".join(filter(None, (r.get("diplotype"), r.get("phenotype"))))
                for r in readings
            )
    return note + " (see Alerts)."


def reads_summary_note(verdict: Mapping[str, Any]) -> str:
    """The Executive Summary's note under a call the reads contradict."""
    note = (
        "The reads disagree with how PharmCAT pairs this call's variants between the "
        "two chromosomes"
    )
    readings = verdict.get("readings") or []
    if 0 < len(readings) <= MAX_NAMES:
        note += f": they read {_phrase(readings)}"
    return (
        f"{note}. Which alleles were found is not in question, only how they are "
        "paired. See Alerts and Warnings."
    )


def alert(result: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Alerts and Warnings' entry for the calls of PharmCAT's the reads contradict, from
    what ``annotate_genes`` put on the rows; None where there are none."""
    items = []
    for gene, verdict in sorted(((result or {}).get("settled") or {}).items()):
        if verdict.get("shows") != "contradicts":
            continue
        detail = f"printed {verdict.get('printed')}"
        readings = verdict.get("readings") or []
        if 0 < len(readings) <= MAX_NAMES:
            detail += f", the reads read {_phrase(readings)}"
        items.append(f"{html.escape(gene)} ({html.escape(detail)})")
    if not items:
        return None
    return (
        f"<p>{CAUTION_SVG} <strong>The reads contradict a pairing PharmCAT chose:"
        f"</strong> {', '.join(items)}. PharmCAT is given no phase and prints the "
        "diplotype its allele definitions explain most specifically. Here one "
        "fragment can carry two of the call's variants, and the reads put them on the "
        "other arrangement. The alleles found are not in question, only how they are "
        "paired, so the phenotype may differ from the one printed. This report prints "
        "PharmCAT's call unchanged.</p>"
    )


def _same(left: Any, right: Any) -> bool:
    """Two diplotypes naming the same pair of alleles, in either order."""
    return sorted(str(left).replace(" ", "").split("/")) == sorted(
        str(right).replace(" ", "").split("/")
    )


def _source_call(report: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """gene -> the one diplotype PharmCAT's matcher printed for it.

    Genes it printed as several, or as a list of haplotypes (DPYD, RYR1), are absent:
    a note naming an alternative to a call the reader cannot see is worse than silence,
    the ground ``annotate_genes`` and ``read_phase.unreached_alternative`` both stand on.
    """
    genes = (report or {}).get("genes")
    if not isinstance(genes, Mapping):
        return {}
    printed: Dict[str, str] = {}
    for block in iter_gene_blocks(genes):
        symbol = str(block.gene_symbol or "").strip().upper()
        if not symbol or symbol in printed or block.call_source != "MATCHER":
            continue
        call = _printed(block.gene_data)
        if call is not None:
            printed[symbol] = f"{call[0]}/{call[1]}"
    return printed


def place_warnings(
    rows: Sequence[Any], report: Optional[Mapping[str, Any]]
) -> List[str]:
    """Move PharmCAT's own ambiguity message up beside the call it is about.

    PharmCAT says of 68 of the 82 unmeasured arrangements in the GeT-RM set what this
    module says of the other 14, and said it first. Until now its sentence printed in
    the list of notes below the gene table while this report's printed in the table, so
    a reader who learned to look beside the call read the 68 as unqualified. They are
    one fact in one place now: the warned call carries PharmCAT's sentence, the rest
    carry this report's, and never both (``annotate_genes`` skips what PharmCAT warned
    about). What the reads show, where they decide it, follows either.

    PharmCAT's words are not touched -- ``pharmcat_messages.paragraphs`` has already
    stripped its markup and collapsed its whitespace, which is all that is done to them
    -- and the note names PharmCAT as their author, because beside the call is where
    this report speaks in its own voice.

    Placed only where the row shows the diplotype the message is about: the message
    opens by naming it ("The assigned genotype is *1/*80+*28; however ..."), so beside a
    row showing anything else it would contradict the cell next to it. Over the 61
    GeT-RM genomes all 68 sit on a single printed diplotype, none on a gene PharmCAT
    called phased, and none names a genotype other than the printed one.

    The entry stays in the row's ``pharmcat_messages`` -- the payload the API and the
    interactive report's gene data carry is unchanged -- marked ``placed`` so the list
    below the table does not print it twice. Returns the genes it placed one for.
    """
    printed = _source_call(report)
    placed: List[str] = []
    for row in rows or []:
        if not isinstance(row, dict) or not pharmcat_called(row):
            continue
        symbol = str(row.get("gene") or "").strip().upper()
        call = printed.get(symbol)
        shown = row.get("diplotype_display") or row.get("diplotype")
        if not call or not shown or not _same(shown, call):
            continue
        # Every ambiguity message on the gene, not the first: all of them qualify the
        # one call, and leaving a second below the table while the first sits beside
        # the call would be the split this change exists to end. PharmCAT raises one
        # per gene in all 61 GeT-RM genomes, so this is for a shape, not a case.
        found = [
            entry
            for entry in row.get("pharmcat_messages") or []
            if isinstance(entry, dict)
            and is_ambiguity(entry)
            and " ".join(entry.get("paragraphs") or []).strip()
        ]
        if not found:
            continue
        for entry in found:
            entry["placed"] = True
        row["pharmcat_ambiguity"] = {
            "source": "PharmCAT",
            "rules": [entry.get("rule") or "" for entry in found],
            "call_note": " ".join(
                " ".join(entry.get("paragraphs") or []).strip() for entry in found
            ),
        }
        placed.append(symbol)
    return placed


def annotate_genes(
    rows: Sequence[Any],
    report: Optional[Mapping[str, Any]],
    path: Optional[Path] = None,
    reads: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Mark every row whose printed call is PharmCAT's own and rests on an arrangement
    the file did not settle, in place; returns what ``coverage_note`` needs.

    ``reads`` is the run's read_phase.json. Where it decides a row's pairing the row
    gets ``pharmcat_reads`` and no "not measured" note, whether or not the callers
    disagree: that is a measurement, not a second doubt.

    Left alone where ``caller_agreement`` already said the printed call is one of two
    readings: two notes making the same shape of point about one call, one from the
    callers disagreeing and one from the definitions, would read as two separate doubts.
    PharmCAT's own warning is not held back there, and ``place_warnings`` runs whatever
    this half finds: it is a first-party statement about its own call, the report has
    always shown it, and the point it makes -- these alleles, paired the other way -- is
    not the point a disagreement makes, which is different alleles.
    """
    hidden = {
        str(row.get("gene") or "").strip().upper()
        for row in rows or []
        if isinstance(row, dict)
        and not (row.get("diplotype_display") or row.get("diplotype"))
    }
    result = unmeasured(report, path, reads, hidden)
    # PharmCAT's own sentence, for the calls it warned about itself, moved up into the
    # same slot. Done whatever ``unmeasured`` found, including when it found nothing:
    # a run can have warnings to place and no alternatives of its own to name.
    counts = result.setdefault("counts", {})
    counts["placed"] = len(place_warnings(rows, report))
    found = result.get("genes") or {}
    verdicts = result.get("reads") or {}
    if not found and not verdicts:
        return result
    marked: Dict[str, Any] = {}
    settled: Dict[str, Any] = {}
    for row in rows or []:
        if not isinstance(row, dict) or not pharmcat_called(row):
            continue
        symbol = str(row.get("gene") or "").strip().upper()
        shown = row.get("diplotype_display") or row.get("diplotype")
        verdict = verdicts.get(symbol)
        if verdict and shown and _same(shown, verdict["printed"]):
            row["pharmcat_reads"] = dict(
                verdict,
                call_note=reads_note(verdict),
                summary_note=reads_summary_note(verdict),
            )
            settled[symbol] = verdict
            continue
        if row.get("caller_disagreement"):
            continue
        finding = found.get(symbol)
        if not finding:
            continue
        # The note is about the call the row shows. A row showing something else --
        # the recommendation call where the source call was not one diplotype, or a
        # row this report built from another lane -- is a different statement, and a
        # note naming the alternative to a call the reader cannot see is worse than
        # silence. app/reports/read_phase.unreached_alternative refuses on the same
        # ground.
        if not shown or not _same(shown, finding["printed"]):
            continue
        row["pharmcat_phase"] = dict(finding, call_note=call_note(finding))
        marked[symbol] = finding
    result["settled"] = settled
    # The paragraph counts what the report printed, not what could have been printed.
    # A finding reaches no row when another note already speaks for that call, or when
    # the row shows a different diplotype, or when the gene has no row at all -- and a
    # paragraph saying "for 1 more this report names it beside the call" beside no such
    # note is the inconsistency a real NA18526 render turned up.
    counts["could_name"] = int(counts.get("named") or 0)
    counts["named"] = len(marked)
    counts["within_reach"] = sum(
        1 for finding in marked.values() if finding.get("within_reach")
    )
    counts["differs"] = sum(
        1
        for finding in marked.values()
        for alternative in finding.get("alternatives") or []
        if alternative.get("phenotype")
        and finding.get("phenotype")
        and alternative["phenotype"] != finding["phenotype"]
    )
    return result


def coverage_note(result: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The Methodology paragraph: what phase this run had, and what that costs.

    In the run-provenance family (``generator.py``'s channel docstring), beside
    ``read_phase.coverage_note``, which says the same kind of thing about the calls PyPGx
    makes. Silent when PharmCAT made no call whose arrangement was in question, which is
    most of the time for a small gene panel and never for a genome.
    """
    counts = (result or {}).get("counts") or {}
    calls = int(counts.get("calls") or 0)
    unphased_calls = int(counts.get("unphased") or 0)
    if not calls or not unphased_calls:
        return None
    warned = int(counts.get("pharmcat_warned") or 0)
    placed = int(counts.get("placed") or 0)
    named = int(counts.get("named") or 0)
    within = int(counts.get("within_reach") or 0)
    version = str(counts.get("pharmcat_version") or "")
    note = (
        "The file PharmCAT read carries no phase, so where a gene has two or more "
        "heterozygous defining positions, which chromosome each variant sits on is not "
        "in the data: PharmCAT reports the diplotype its allele definitions explain "
        f"most specifically. {unphased_calls} of the {calls} calls it made here "
        f"{'rests' if unphased_calls == 1 else 'rest'} on such an arrangement. "
    )
    # Said in this order because it is the order of authority: PharmCAT's own warning
    # first, this report's reading of its definitions second, and silence last.
    if warned:
        # Where the report put every one of them beside its call, the paragraph says
        # so; where one did not reach a row -- the row shows a different diplotype, or
        # the gene has none -- it says only that PharmCAT named it, which is true
        # wherever its words ended up. Promising a note no row carries is the
        # inconsistency a real NA18526 render turned up for the other half.
        note += (
            f"PharmCAT names the other reading itself for "
            f"{'it' if warned == 1 and unphased_calls == 1 else f'{warned} of them'}, "
            + (
                "in its own words beside the call. "
                if placed == warned
                else "in its own words. "
            )
        )
    if named:
        # "more" only after PharmCAT's own count, or it is more than nothing.
        note += (
            f"For {named} {'more' if warned else 'of them'}, read from the same "
            "definitions, this report names it beside the call. "
        )
    elif (
        warned < unphased_calls
        and not int(counts.get("could_name") or 0)
        and not int(counts.get("unchecked") or 0)
    ):
        # Only where every call was checked and nothing was found, not merely where
        # nothing was printed: a reading another note speaks for, or a call this
        # module cannot reproduce, is not "no other reading".
        note += (
            "For the rest, these definitions allow no other reading of the variants "
            "that were found. "
        )
    settled = (result or {}).get("settled") or {}
    showed = []
    for shows, verb in (("agrees", "agree with"), ("contradicts", "contradict")):
        genes = sorted(
            html.escape(gene)
            for gene, verdict in settled.items()
            if verdict.get("shows") == shows
        )
        if genes:
            listed = ", ".join(genes[:-1]) + " and " if len(genes) > 1 else ""
            showed.append(f"{verb} the pairing of {listed}{genes[-1]}")
    if showed:
        note += (
            "This sample's reads, which PharmCAT is not given, "
            f"{', and '.join(showed)}. "
        )
    note += "Which alleles were found is not in question, only how they are paired"
    if within:
        note += (
            f"; {within} of the readings named here "
            f"{'rests' if within == 1 else 'rest'} on two positions close enough for "
            "one sequencing fragment to carry both, so reads could settle "
            f"{'it' if within == 1 else 'them'}"
        )
    if version:
        note += f". The definitions are PharmCAT {version}'s, from ClinPGx"
    return f"<p class='run-provenance'>{note}.</p>"
