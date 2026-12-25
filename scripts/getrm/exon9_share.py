#!/usr/bin/env python3
"""Does a CYP2D6 call name the right number of *36 copies? Counted from the reads.

*36 is *10 with exon 9 converted to CYP2D7's sequence, so a *36 copy adds a CYP2D7-type
exon 9 and every other CYP2D6 copy adds a CYP2D6-type one. The share of CYP2D6-type
reads there, over both genes together, is therefore fixed by the call:

    CYP2D6-type copies / (every CYP2D6 copy + CYP2D7's two)

Both genes' reads are pooled, whatever locus or mapping quality the aligner gave them:
a hybrid's reads map to either gene, and the ratio needs no depth normalization, which
is what makes CYP2D6's depth hard to read (CYP2D7's reads inflate it). A read is typed
by the 14 bases below that tell the genes apart, which one 2x150 read covers, and is
left out unless 80% of the ones it carries agree. c.1457G>C (42126611) is not one of
them: *2, *10 and many other alleles carry CYP2D7's base there without a conversion.

It counts copies. It cannot say which chromosome a copy is on.

Results on the GeT-RM genomes are in caller-augmentation.md.

Needs pysam, which the pypgx image has:

  docker run --rm -v "$PWD/scripts/getrm:/s:ro" -v ~/getrm:/g -v ./reference:/reference:ro \\
    -e 'REF_PATH=/reference/cram-cache/%2s/%2s/%s' --entrypoint python \\
    zaromicsresearch/zaropgx-pypgx:TAG /s/exon9_share.py /g/results/calls.tsv /g/cuts
"""

from __future__ import annotations

import argparse
import csv
import math
import pathlib
import re
from typing import Dict, List, Optional, Tuple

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

#: The hybrids in GeT-RM's calls whose exon 9 is CYP2D7's.
CYP2D7_EXON9 = {"*36", "*68"}
CYP2D7_COPIES = 2

MIN_SITES = 5  # sites a fragment must cover to be typed
AGREE = 0.8  # share of them that must say the same gene
MIN_READS = 20
Z = 3.29  # 99.9%, two-sided: a run is dozens of genomes, so 95% cries wolf


def copies(diplotype: str) -> Optional[List[str]]:
    """Every CYP2D6 copy a diplotype names, or None when it cannot be read.

    *5 is the deletion, so it adds none. GeT-RM brackets an allele one assay saw: as a
    tandem member, "(*68)+*4", it is counted; as an alternative reading, "*2 (*35)", it
    is the same number of copies of the same type and is dropped.

    Every allele but *36 and *68 counts as one CYP2D6-type copy. That is an assumption
    for any other hybrid, not checked: the two genomes GeT-RM calls with *13 (NA19785,
    NA19790) are not among the 31 scored.
    """
    text = re.sub(r"(\*\w+)\s*\(\*\w+\)", r"\1", str(diplotype or ""))
    text = re.sub(r"[()\s]", "", text)
    if text.count("/") != 1:
        return None
    named: List[str] = []
    for token in re.split(r"[/+]", text):
        match = re.fullmatch(r"(\*\d+)(?:x(\d+))?", token)
        if not match:
            return None
        named += [match[1]] * int(match[2] or 1)
    return [allele for allele in named if allele != "*5"]


def expected_share(diplotype: str) -> Optional[float]:
    """The CYP2D6-type share this diplotype predicts at exon 9."""
    named = copies(diplotype)
    if named is None:
        return None
    own = sum(allele not in CYP2D7_EXON9 for allele in named)
    return own / (len(named) + CYP2D7_COPIES)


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


def count(cram: pathlib.Path) -> Dict[str, int]:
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


def fits(share: Optional[float], low: float, high: float) -> str:
    if share is None:
        return "unreadable"
    return "yes" if low <= share <= high else "NO"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("calls", help="score.py's calls.tsv")
    parser.add_argument("cuts", type=pathlib.Path, help="the cuts cut.sh made")
    args = parser.parse_args()

    with open(args.calls, encoding="utf-8", newline="") as handle:
        rows = [
            row
            for row in csv.DictReader(handle, delimiter="\t")
            if row["gene"] == "CYP2D6" and row["role"] == "report"
        ]
    print("sample\treads\tambiguous\tshare\t99.9%\tgetrm\tfits\tzaropgx\tfits")
    for row in rows:
        cram = args.cuts / f"{row['sample']}.pgx.cram"
        if not cram.exists():
            print(f"{row['sample']}\tno cut")
            continue
        try:
            found = count(cram)
        except ValueError as exc:  # one sample's file must not stop the table
            print(f"{row['sample']}\t{exc}")
            continue
        total = found["CYP2D6"] + found["CYP2D7"]
        if total < MIN_READS:
            print(f"{row['sample']}\t{total}\ttoo few reads")
            continue
        low, high = interval(found["CYP2D6"], total)
        print(
            f"{row['sample']}\t{total}\t{found['ambiguous']}"
            f"\t{found['CYP2D6'] / total:.3f}\t{low:.2f}-{high:.2f}"
            f"\t{row['getrm']}\t{fits(expected_share(row['getrm']), low, high)}"
            f"\t{row['zaropgx']}\t{fits(expected_share(row['zaropgx']), low, high)}"
        )


if __name__ == "__main__":
    main()
