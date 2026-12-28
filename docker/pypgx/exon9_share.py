"""Count CYP2D6 and CYP2D7 exon 9 fragments in an alignment.

*36 is *10 with exon 9 converted to CYP2D7's sequence, so a *36 copy adds a
CYP2D7-type exon 9 and every other CYP2D6 copy adds a CYP2D6-type one. The share
of CYP2D6-type reads there, over both genes together, is fixed by the number of
*36 copies. This module counts that share. It does not know what any call
asserts; the report compares the share with the printed call
(app/reports/exon9.py).

The counting is the same as scripts/getrm/exon9_share.py, which measured the
GeT-RM genomes. Both genes' reads are pooled. A read is typed by 14 bases that
tell the genes apart, and is left out unless 80% of the ones it carries agree.
c.1457G>C (42126611) is not one of them.

It counts copies. It cannot say which chromosome a copy is on.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: GRCh38 chr22, 1-based: (CYP2D6 position, its base, CYP2D7's base at the same place).
SITES = (
    (42126598, "A", "G"),
    (42126619, "G", "A"),
    (42126622, "A", "G"),
    (42126623, "G", "C"),
    (42126624, "C", "T"),
    (42126625, "A", "G"),
    (42126627, "A", "C"),
    (42126633, "C", "G"),
    (42126635, "T", "G"),
    (42126636, "G", "A"),
    (42126658, "A", "G"),
    (42126660, "T", "C"),
    (42126663, "G", "C"),
    (42126667, "C", "G"),
)
#: CYP2D7's position is CYP2D6's plus this, at every site above.
TO_CYP2D7 = 13704

MIN_SITES = 5  # sites a fragment must cover to be typed
AGREE = 0.8  # share of them that must say the same gene
MIN_READS = 20
Z = 3.29  # 99.9%, two-sided: a run is dozens of genomes, so 95% cries wolf


def read_type(cyp2d6: int, cyp2d7: int) -> Optional[str]:
    """Which gene's exon 9 a fragment carries, from its count of each gene's bases."""
    seen = cyp2d6 + cyp2d7
    if seen < MIN_SITES:
        return None
    if cyp2d6 >= AGREE * seen:
        return "CYP2D6"
    if cyp2d7 >= AGREE * seen:
        return "CYP2D7"
    return "ambiguous"


def interval(hits: int, total: int, z: float = Z) -> Tuple[float, float]:
    """The Wilson interval of a share."""
    share = hits / total
    middle = share + z * z / (2 * total)
    half = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return (middle - half) / scale, (middle + half) / scale


def count(cram: Path) -> Dict[str, int]:
    """Fragments of each type over both genes' exon 9. Raises ValueError for a file
    with no chr22 (named "chr22" or "22") or no index."""
    import pysam  # here, so the arithmetic above is testable without it

    fragments: Dict[str, List[int]] = {}
    with pysam.AlignmentFile(str(cram)) as reads:
        contig = next((n for n in ("chr22", "22") if n in reads.references), None)
        if contig is None:
            raise ValueError("no chr22 (or 22) in the alignment")
        for shift in (0, TO_CYP2D7):
            bases = {pos - 1 + shift: (own, other) for pos, own, other in SITES}
            for read in reads.fetch(contig, min(bases), max(bases) + 1):
                if (
                    read.is_duplicate
                    or read.is_secondary
                    or read.is_supplementary
                    or read.is_qcfail
                    or read.is_unmapped
                    or read.query_qualities is None  # no base to vouch for
                ):
                    continue
                tally = fragments.setdefault(read.query_name, [0, 0])
                for at, position in read.get_aligned_pairs(matches_only=True):
                    if position in bases and read.query_qualities[at] >= 15:
                        base = read.query_sequence[at].upper()
                        tally[0] += base == bases[position][0]
                        tally[1] += base == bases[position][1]
    found = {"CYP2D6": 0, "CYP2D7": 0, "ambiguous": 0}
    for own, other in fragments.values():
        kind = read_type(own, other)
        if kind:
            found[kind] += 1
    return found


def check(alignment_path: Path, assembly: str = "GRCh38") -> dict:
    """The exon 9 count for one alignment: status, reads, share and interval.

    Answers whatever happens: a run must not fail because exon 9 could not be
    counted. GRCh37 is not counted: the sites above are GRCh38 coordinates.
    """
    if str(assembly) not in ("GRCh38", "hg38"):
        return {
            "status": "not_run",
            "reason": "CYP2D6 exon 9 is counted on GRCh38 coordinates.",
        }
    path = Path(alignment_path)
    if not path.exists():
        return {
            "status": "not_run",
            "reason": "The alignment is not readable here.",
        }
    try:
        found = count(path)
    except ValueError as exc:
        return {"status": "not_run", "reason": str(exc)}
    except Exception as exc:  # the count is worth less than the run
        logger.exception("Exon 9 count failed")
        return {"status": "failed", "reason": f"The check failed: {exc}"[:500]}
    total = int(found["CYP2D6"]) + int(found["CYP2D7"])
    result = {"status": "done", "reads": total, "counts": found}
    if total < MIN_READS:
        result["too_few"] = True
        return result
    low, high = interval(found["CYP2D6"], total)
    result["share"] = found["CYP2D6"] / total
    result["low"] = low
    result["high"] = high
    return result
