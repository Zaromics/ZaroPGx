# app/api/utils/consumer_array.py
"""A 23andMe or AncestryDNA export, read onto PharmCAT's own GRCh38 positions.

Pure over text, so the app can plan an upload and gatk-api can convert one from the same
code: this module is the canonical copy and the gatk-api image gets it by COPY, the
pattern `fastq_platform` already uses. Nothing here opens a file or runs a tool.

WHY rsID AND NOT COORDINATES. The obvious conversion is `bcftools convert --tsv2vcf`
followed by the liftover the GRCh37 VCF lane already has, and it is WRONG. A chip's
homozygous-reference call becomes `REF=T ALT=.`, and where the reference allele differs
between builds Picard rejects the row `MismatchedRefAllele` -- `RECOVER_SWAPPED_REF_ALT`
needs an ALT to swap with and a reference-only row has none. MEASURED: **rs6025 (Factor V
Leiden) is silently dropped**, because GRCh37 carries T as reference at that position and
GRCh38 carries C. Seven of PharmCAT's 1,226 positions lift by REF/ALT swap and every one
is exposed to it.

A chip reports OBSERVED BASES, which are a property of the DNA and not of a reference, so
keying on the rsID and translating against PharmCAT's own GRCh38 REF/ALT is both simpler
and correct: no chain, no liftover, no b37 reference, and the output is already on the
positions PharmCAT will look at. Verified on all 8 rows of a synthetic chip file, rs6025
included (`TT` -> `1/1`, homozygous Leiden, which the lift-then-convert path lost).
**1,018 of the 1,226 positions carry an rs identifier**, and all five single-position
genes do (ABCG2, F2, F5, IFNL3, VKORC1), as do CYP2C19 35/35, SLCO1B1 35/35 and
CYP4F2 20/20.

WHAT A CHIP CAN ACTUALLY DELIVER, measured end to end through the real pipeline. Five
PharmCAT genes have exactly ONE defining position -- ABCG2, F2, F5, IFNL3, VKORC1 -- and
a chip determines all five completely. But only THREE reach a report: PharmCAT's matcher
calls all five and its calls-only TSV lists all five, while **report.json's `genes`
section carries only ABCG2, IFNL3 and VKORC1**. F2 and F5 have no CPIC/DPWG/FDA guideline
annotation, so the reporter leaves them out of the gene blocks, and this repo reads
report.json by preference (docker/pharmcat/pharmcat.py). So the deliverable is ABCG2
(rosuvastatin, allopurinol), IFNL3 (peginterferon) and VKORC1 (warfarin sensitivity) --
three genes, all three with CPIC guidance -- plus F2/F5 only on the TSV lane, which is
off by default.

THE CEILING, MEASURED. The three genes above are what a vendor's own marker selection
leaves callable, not what this lane can do. Fed a chip-shaped file carrying EVERY
rs-identified PharmCAT position -- 998 rows, genotypes from GIAB's public NA12878
benchmark -- the report called 20 genes, and the calls agree with GeT-RM's consensus for
that sample wherever both speak: CYP2C19 *1/*2, CYP3A5 *3/*3, NAT2 *4/*5, SLCO1B1 *1/*15,
TPMT *1/*1, CYP2B6, CYP3A4 and CYP4F2 all *1/*1. So the limit on a real export is which
markers the vendor chose to put on the chip, not the conversion, the rsID mapping or
anything downstream of them.

A chip cannot determine CYP2C9, CYP2C19, CYP2D6, TPMT, NUDT15 or DPYD, and the AMP/CAP
Tier 1 gate (app/pharmcat/amp_tier1.py) is what declines them rather than printing a
reference call built out of positions nobody read. That gate is a PREREQUISITE of this
lane, not a companion: without it PharmCAT reports `CYP2C9 Normal Metabolizer, Activity
Score 2.0` from two positions. Measured on this converter's own output: PharmCAT called
ABCG2, CYP2C19 *1/*1, IFNL3 and VKORC1; the gate withheld CYP2C19 for being unable to
assess *2 and *3; the report shows ABCG2, IFNL3 and VKORC1.

THE TRAPS, each measured with bcftools 1.24 or on a vendor's own format:

* **AncestryDNA writes the two alleles in two columns.** Fed to `--tsv2vcf` as-is,
  bcftools reads only the first and invents a second: `rs6025 1 169519049 T T` comes out
  `T N 0/1`, turning a Factor V Leiden reference call into a heterozygote against an
  allele that does not exist. The columns are joined here instead, and the vendor's shape
  is read off the row's own field count rather than trusted from a label -- a mislabeled
  AncestryDNA file read as 23andMe's shape does not error, it produces wrong genotypes.
* **The `I`/`D` insertion-deletion coding is not a sequence**, so those rows cannot be
  represented. UGT1A1*28's TA repeat is one of them. Counted, not guessed at.
* **A base matching neither REF nor ALT** is a strand or multi-allelic problem, not a
  genotype: it becomes a no-call and is counted, never forced onto the nearest allele.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: Genotypes that mean "the chip tried this position and failed", as the vendors write
#: them. Kept as an explicit no-call rather than dropped: a position the chip could not
#: read is not the same as one it does not carry, and the two produce different report
#: wording downstream (pharmcat_parser.position_coverage counts them apart).
NO_CALL_GENOTYPES = frozenset({"--", "-", "00", "0", "NN", "N", "..", ".", "DD", "II"})
#: The insertion/deletion coding, which names no sequence. `II`/`DD` are also in the set
#: above so a homozygous one reads as a no-call; any genotype CONTAINING I or D is
#: unrepresentable and counted separately.
INDEL_CODES = frozenset({"I", "D"})
#: AncestryDNA's header row carries no `#`, so it is recognized by its first field.
HEADER_FIRST_FIELD = "rsid"
_BASES = frozenset("ACGT")
_NO_CALL_CHARS = frozenset("-0N.")

#: The line this module writes at the top of a table it normalized (a PLINK fileset, an
#: archive's member, one sample out of a multi-sample report), so whoever reads the
#: table next -- gatk-api's /array-to-vcf -- names the source and knows its strand.
TABLE_BANNER = "ZaroPGx genotype table:"

#: Who wrote a file, recognized from its own comment banner, in the order tried. The
#: key is what ``ArrayReading.vendor_shape`` reports. Every one of these vendors
#: publishes genotypes on the plus strand of the reference, which is what lets a
#: palindromic (A/T, C/G) position be read without a strand check. Living DNA, Genes
#: for Good, DNA.Land, SelfDecode and WeGene all write 23andMe's commented header row,
#: so before their banners were read each was taken for a 23andMe export, and the plan
#: quoted 23andMe's chip coverage at a Living DNA customer.
VENDOR_BANNERS: Tuple[Tuple[str, str], ...] = (
    ("23andme", "23andme"),
    ("ancestrydna", "ancestrydna"),
    ("myheritage", "myheritage"),
    ("famfinder", "ftdna"),
    ("familytreedna", "ftdna"),
    ("family tree dna", "ftdna"),
    ("living dna", "livingdna"),
    ("livingdna", "livingdna"),
    ("genes for good", "genesforgood"),
    ("dna.land", "dnaland"),
    ("selfdecode", "selfdecode"),
    ("wegene", "wegene"),
    ("tellmegen", "tellmegen"),
    ("23mofang", "23mofang"),
    ("adntro", "adntro"),
    ("mapmygenome", "mapmygenome"),
)

#: How each vendor key is written for a reader. One table for the plan, the report and
#: the FHIR bundle, so the three cannot name one file three ways.
VENDOR_NAMES: Dict[str, str] = {
    "23andme": "23andMe",
    "ancestrydna": "AncestryDNA",
    "myheritage": "MyHeritage",
    "ftdna": "FamilyTreeDNA",
    "livingdna": "Living DNA",
    "genesforgood": "Genes for Good",
    "dnaland": "DNA.Land",
    "selfdecode": "SelfDecode",
    "wegene": "WeGene",
    "tellmegen": "tellmeGen",
    "23mofang": "23Mofang",
    "adntro": "ADNTRO",
    "mapmygenome": "Mapmygenome",
    "illumina": "Illumina GenomeStudio",
    "plink": "PLINK",
    "table": "genotype table",
}

#: Column names, lower-cased with runs of spaces, underscores and hyphens collapsed to
#: one space. A header row is recognized when it names an identifier column and either
#: a genotype column or both allele columns.
_ID_COLUMNS = (
    "rsid",
    "rs id",
    "rs",
    "rs#",
    "snp",
    "snp name",
    "snp id",
    "snpid",
    "name",
    "marker",
    "markername",
    "marker name",
    "id",
    "variant id",
)
_GENOTYPE_COLUMNS = ("genotype", "result", "gt", "call", "genotypes")
_SAMPLE_COLUMNS = ("sample id", "sample name", "sample", "iid")
#: Illumina's allele columns carry the strand they are reported on. Only "Plus" is the
#: reference's own strand; "Forward" is dbSNP's submitted strand and "Top" Illumina's
#: own convention, so a file in either has to have its strand established from the data.
_ALLELE_STRANDS = {"": None, "plus": "plus", "forward": "unknown", "top": "unknown"}


def _column_key(name: str) -> str:
    cleaned = name.strip().strip('"').strip().lower()
    # Mapmygenome exports Illumina's columns through R, which spells "Allele1 - Plus"
    # as "Allele1...Plus" and "Sample ID" as "Sample.ID".
    for sep in ("_", "-", "."):
        cleaned = cleaned.replace(sep, " ")
    return " ".join(cleaned.split())


@dataclass(frozen=True)
class _Layout:
    """Where a table keeps what this module reads, from its header row."""

    width: int
    rsid: int
    keys: Tuple[str, ...] = ()
    #: Whether the header row was a `#` comment, which is 23andMe's convention and not
    #: AncestryDNA's; with no banner, it is what tells their exports apart.
    commented: bool = False
    genotype: Optional[int] = None
    allele1: Optional[int] = None
    allele2: Optional[int] = None
    sample: Optional[int] = None
    #: "plus" or "unknown" when the header itself says which strand the alleles are on.
    strand: Optional[str] = None
    #: Illumina reports name the SNP and, separately, its rs identifier; the latter wins.
    rsid_preferred: Optional[int] = None


def _header_layout(fields: List[str], commented: bool = False) -> Optional[_Layout]:
    keys = [_column_key(f) for f in fields]
    rsid = next((i for i, k in enumerate(keys) if k in _ID_COLUMNS), None)
    if rsid is None:
        return None
    preferred = next((i for i, k in enumerate(keys) if k in ("rsid", "rs id")), None)
    genotype = next((i for i, k in enumerate(keys) if k in _GENOTYPE_COLUMNS), None)
    sample = next((i for i, k in enumerate(keys) if k in _SAMPLE_COLUMNS), None)
    allele1 = allele2 = None
    strand: Optional[str] = None
    for suffix, side in _ALLELE_STRANDS.items():
        tail = f" {suffix}" if suffix else ""
        first = next(
            (
                i
                for i, k in enumerate(keys)
                if k in (f"allele1{tail}", f"allele 1{tail}")
            ),
            None,
        )
        second = next(
            (
                i
                for i, k in enumerate(keys)
                if k in (f"allele2{tail}", f"allele 2{tail}")
            ),
            None,
        )
        if first is not None and second is not None:
            allele1, allele2, strand = first, second, side
            break
    if genotype is None and allele1 is None:
        return None
    return _Layout(
        width=len(fields),
        rsid=rsid,
        keys=tuple(keys),
        commented=commented,
        genotype=genotype,
        allele1=allele1,
        allele2=allele2,
        sample=sample,
        strand=strand,
        rsid_preferred=preferred if preferred != rsid else None,
    )


def _split(line: str) -> List[str]:
    """A row's fields, whatever the vendor delimited them with.

    Tab first: every TSV export. Then comma, with every double quote removed rather than
    parsed -- no field in a genotype export can hold a comma, and MyHeritage has shipped
    files whose quoting is broken (`"rs1"",""1"",""101"",""AA"`) that a CSV parser
    reads as one field. Then any run of whitespace, which is PLINK's own convention.
    """
    if "\t" in line:
        return [f.strip().strip('"').strip() for f in line.split("\t")]
    if "," in line:
        return [f.strip() for f in line.replace('"', "").split(",")]
    return line.split()


def _unbannered_vendor(layout: _Layout) -> str:
    """Who wrote a file with a header row and no banner, from the header alone.

    Only the two header rows the first vendors are known by keep those vendors' names;
    FamilyTreeDNA writes no banner and names its genotype column RESULT. Anything else
    is a genotype table of unknown origin, so the plan does not quote some vendor's chip
    figures at it.
    """
    keys = layout.keys
    if layout.commented and keys[:3] == ("rsid", "chromosome", "position"):
        return "23andme"
    if not layout.commented and keys[:5] == (
        "rsid",
        "chromosome",
        "position",
        "allele1",
        "allele2",
    ):
        return "ancestrydna"
    if layout.genotype is not None and keys[layout.genotype] == "result":
        return "ftdna"
    return "table"


def _banner_vendor(text: str) -> Optional[str]:
    lowered = text.lower()
    for needle, key in VENDOR_BANNERS:
        if needle in lowered:
            return key
    return None


def _table_banner(text: str) -> Dict[str, str]:
    """``key=value`` pairs from this module's own banner, or {}."""
    if not text.startswith(TABLE_BANNER):
        return {}
    pairs = {}
    for token in text[len(TABLE_BANNER) :].split():
        key, _, value = token.partition("=")
        if value:
            pairs[key.strip().lower()] = value.strip()
    return pairs


def identify_export(lines: Iterable[Any]) -> Optional[str]:
    """Who wrote a genotype export, read from its first lines; None if it is not one.

    The vendor key ``array_genotypes`` would report, decided before reading the body:
    the file's own banner first, then its header row. A file with neither is not
    claimed -- a headerless body of `rs1  1  82154  AA` rows is what every vendor
    writes, so it says nothing about which one, and a plain `.txt` that happens to
    hold numbers must not be swallowed as a genotype file.
    """
    banner: Optional[str] = None
    for raw in lines:
        line = str(raw).rstrip("\r\n").lstrip("\ufeff")
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            body = stripped.lstrip("#").strip()
            own = _table_banner(body)
            if own.get("vendor"):
                return own["vendor"]
            if banner is None:
                banner = _banner_vendor(body)
            cells = _split(body)
            if cells and _column_key(cells[0]) in _ID_COLUMNS:
                layout = _header_layout(cells, commented=True)
                if layout is not None:
                    return banner or _unbannered_vendor(layout)
            continue
        if stripped.lower() == "[header]":
            return banner or "illumina"
        layout = _header_layout(_split(line))
        if layout is not None:
            return banner or _unbannered_vendor(layout)
        return None
    return None


@dataclass
class ArrayReading:
    """What a chip export turned out to hold. Every count is of ROWS."""

    genotypes: Dict[str, str] = field(default_factory=dict)
    vendor_shape: Optional[str] = None
    total: int = 0
    no_calls: int = 0
    indels: int = 0
    malformed: int = 0
    duplicated: int = 0
    #: "plus" when the file is known to report the reference's plus strand -- every
    #: consumer vendor above, and an Illumina report's Plus columns -- else "unknown".
    strand: str = "plus"
    #: The samples a multi-sample table holds, in order of first appearance. Only the
    #: chosen one's rows are read (``sample=``), or the first's when none was chosen.
    samples: List[str] = field(default_factory=list)
    #: Rows that are not genotypes but must still be counted downstream, as
    #: (rsid, raw genotype): no-calls and indel-coded rows. A normalized table writes
    #: them back so the conversion's own counts come out the same.
    uncalled: List[Tuple[str, str]] = field(default_factory=list)


def array_genotypes(lines: Iterable[Any], sample: Optional[str] = None) -> ArrayReading:
    """Read a vendor export into ``{rsid: genotype}``, with everything it dropped.

    The layout comes from the file's own header row where it has one -- commented
    (23andMe and every vendor that copied it) or not (AncestryDNA, MyHeritage,
    FamilyTreeDNA, Illumina) -- and otherwise from the first data row's field count: 4
    for one genotype column, 5 for two allele columns. Either way a later row with a
    different field count is counted ``malformed`` and dropped, because a file that
    contradicts itself about its own format is not one to guess about.

    The vendor comes from the file's banner. A file with none is labeled by its layout,
    "23andme" for one genotype column and "ancestrydna" for two, which is what those
    two shapes were taken to be before any other vendor was read.

    Chromosome and position are read and discarded on purpose: this lane keys on the
    rsID, so a vendor's chromosome coding (23andMe's older numeric 23/24/25/26) cannot
    silently lose the X-linked positions the way a coordinate-keyed conversion would.

    A genotype is upper-cased with any separator removed (``A/G``, ``A G``), and a
    repeated rsID keeps the FIRST and counts the rest: two different genotypes for one
    position cannot both be true, and picking the later one silently would be a choice
    disguised as parsing.
    """
    reading = ArrayReading()
    layout: Optional[_Layout] = None
    expected: Optional[int] = None
    vendor: Optional[str] = None
    declared_strand: Optional[str] = None
    in_preamble = False
    chosen = sample.strip() if sample and sample.strip() else None
    for raw in lines:
        line = str(raw).rstrip("\r\n").lstrip("\ufeff")
        # `.strip()` for the emptiness test, not `not line`: a whitespace-only line is
        # not a record, and counting it malformed inflates the dropped-row figures the
        # report quotes.
        if not line.strip():
            continue
        if line.startswith("#"):
            body = line.lstrip("#").strip()
            own = _table_banner(body)
            if own:
                vendor = own.get("vendor") or vendor
                declared_strand = own.get("strand") or declared_strand
            elif vendor is None:
                vendor = _banner_vendor(body)
            if layout is None and expected is None:
                # A commented header row starts with its identifier column (`# rsid`,
                # `# name,chromosome,...`, `# MARKERNAME`). Requiring that keeps a
                # sentence in a vendor's preamble that happens to contain "name" and
                # "genotype" from being taken for one, which would turn every data row
                # after it into a malformed one.
                cells = _split(body)
                if cells and _column_key(cells[0]) in _ID_COLUMNS:
                    layout = _header_layout(cells, commented=True)
            continue
        # Illumina GenomeStudio's report: a `[Header]` section of key/value lines, then
        # `[Data]` and the column header row.
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_preamble = stripped.lower() != "[data]"
            if vendor is None:
                vendor = "illumina"
            continue
        if in_preamble:
            continue
        fields = _split(line)
        if layout is None and expected is None:
            found = _header_layout(fields)
            if found is not None:
                layout = found
                continue
            if fields and fields[0].strip().lower() == HEADER_FIRST_FIELD:
                continue
        reading.total += 1
        if layout is None and expected is None:
            if len(fields) == 4:
                expected = 4
            elif len(fields) == 5:
                expected = 5
            else:
                reading.malformed += 1
                continue
        if reading.vendor_shape is None:
            if vendor is not None:
                reading.vendor_shape = vendor
            elif layout is not None:
                reading.vendor_shape = _unbannered_vendor(layout)
            else:
                reading.vendor_shape = "23andme" if expected == 4 else "ancestrydna"

        width = layout.width if layout is not None else expected
        if len(fields) != width:
            # AncestryDNA has shipped rows with a doubled tab (`rs2<TAB><TAB>1<TAB>...`).
            # No field of a genotype row is legitimately empty, so a row that comes to
            # exactly the right width without its empty fields is that, not a second
            # format.
            filled = [f for f in fields if f.strip()]
            if len(fields) > width and len(filled) == width:
                fields = filled
            else:
                reading.malformed += 1
                continue

        if layout is not None and layout.sample is not None:
            who = fields[layout.sample].strip()
            if who not in reading.samples:
                reading.samples.append(who)
            if chosen is None:
                chosen = who
            if not same_sample(who, chosen):
                continue

        if layout is None:
            rsid = fields[0].strip()
            genotype = (
                fields[3].strip()
                if expected == 4
                else fields[3].strip() + fields[4].strip()
            )
        else:
            rsid = fields[layout.rsid].strip()
            if layout.rsid_preferred is not None:
                better = fields[layout.rsid_preferred].strip()
                if better.lower().startswith("rs"):
                    rsid = better
            if layout.genotype is not None:
                genotype = fields[layout.genotype].strip()
            else:
                genotype = (
                    fields[layout.allele1].strip() + fields[layout.allele2].strip()
                )
        genotype = "".join(genotype.split()).replace("/", "").replace("|", "").upper()
        if not rsid.lower().startswith("rs"):
            # An internal probe id ("i3002742" on 23andMe, "1:101" on tellmeGen) names
            # no dbSNP record, so nothing can be mapped from it. Not malformed in the
            # file's own terms -- just not usable here.
            reading.malformed += 1
            continue
        rsid = "rs" + rsid[2:]
        # `--` in each of two allele columns joins to `----`: still a no-call.
        if genotype in NO_CALL_GENOTYPES or (
            genotype and set(genotype) <= _NO_CALL_CHARS
        ):
            reading.no_calls += 1
            reading.uncalled.append((rsid, genotype))
            continue
        if any(code in genotype for code in INDEL_CODES):
            reading.indels += 1
            reading.uncalled.append((rsid, genotype))
            continue
        if not genotype or any(base not in _BASES for base in genotype):
            reading.malformed += 1
            continue
        if rsid in reading.genotypes:
            reading.duplicated += 1
            continue
        reading.genotypes[rsid] = genotype

    if declared_strand in ("plus", "unknown"):
        reading.strand = declared_strand
    elif layout is not None and layout.strand is not None:
        reading.strand = layout.strand
    elif reading.vendor_shape in ("illumina", "plink", "table"):
        reading.strand = "unknown"
    return reading


# --- PLINK ---------------------------------------------------------------------------
#
# A PLINK fileset is how genotyping data leaves a lab, a biobank or a research array: a
# binary `.bed` with its `.bim` (one variant per line) and `.fam` (one sample per line),
# or the older text pair `.ped`/`.map`. Its alleles are bases on a strand PLINK does not
# record, so a reading from PLINK is always ``strand="unknown"`` and map_to_positions
# establishes the strand from the data.

#: `.bed` begins with these two bytes, then 1 for variant-major order (the only order
#: PLINK 1.9 and 2 write; 0, sample-major, is PLINK 0.99's and is refused).
PLINK_BED_MAGIC = b"\x6c\x1b"


class PlinkError(ValueError):
    """A fileset that cannot be read, with a sentence for the person who uploaded it."""


def sample_key(name: str) -> str:
    """A sample name as the upload form can carry it.

    The form turns each run of whitespace into one underscore and accepts only
    letters, digits, `.`, `_` and `-` (upload_router.sample_identifier_from_form), so
    "Sample 1" arrives as "Sample_1" and "S#3" cannot be typed at all. A file's
    sample is matched by this form as well as by its own spelling, and refusals list
    samples in it, so whatever they list can be entered.
    """
    collapsed = re.sub(r"\s+", "_", str(name).strip())
    return re.sub(r"[^A-Za-z0-9._-]", "_", collapsed)


def same_sample(name: str, given: str) -> bool:
    return name.strip() == given.strip() or sample_key(name) == sample_key(given)


def matching_samples(samples: List[str], given: str) -> List[int]:
    """Indexes of ``samples`` that ``given`` names: exactly if any does, else by
    sample_key."""
    exact = [i for i, name in enumerate(samples) if name.strip() == given.strip()]
    if exact:
        return exact
    return [i for i, name in enumerate(samples) if same_sample(name, given)]


def listed_samples(samples: List[str], limit: int = 10) -> str:
    shown = ", ".join(sample_key(name) for name in samples[:limit])
    if len(samples) > limit:
        shown += f", and {len(samples) - limit:,} more"
    return shown


def _fam_samples(fam_lines: Iterable[Any]) -> List[str]:
    """The `.fam`'s sample identifiers (IID, column 2), in file order."""
    samples = []
    for raw in fam_lines:
        fields = str(raw).split()
        if len(fields) >= 2:
            samples.append(fields[1])
    return samples


def _pick_sample(samples: List[str], sample: Optional[str]) -> int:
    if not samples:
        raise PlinkError("The PLINK fileset lists no samples.")
    # One sample is the one analyzed, whatever the form's sample identifier says: that
    # field also names the report, and need not be the .fam's ID.
    if len(samples) == 1:
        return 0
    if sample and sample.strip():
        found = matching_samples(samples, sample)
        if len(found) == 1:
            return found[0]
        if found:
            raise PlinkError(
                f"The PLINK fileset holds {len(found):,} samples with the individual "
                f"ID {sample_key(sample)} (in different families), so which one to "
                "analyze cannot be told from it."
            )
        raise PlinkError(
            f"The PLINK fileset holds {len(samples):,} samples, and none has the "
            f"identifier given ({sample_key(sample)}). Its individual IDs (the .fam's "
            f"second column): {listed_samples(samples)}."
        )
    raise PlinkError(
        f"The PLINK fileset holds {len(samples):,} samples, and only one is analyzed. "
        "Enter the individual ID of the one to analyze as the sample identifier: "
        f"{listed_samples(samples)}."
    )


def _plink_call(reading: "ArrayReading", rsid: str, a: str, b: str) -> None:
    """Record one PLINK genotype, given as its two alleles, into ``reading``."""
    reading.total += 1
    if not rsid.lower().startswith("rs"):
        reading.malformed += 1
        return
    rsid = "rs" + rsid[2:]
    genotype = (a + b).upper()
    if "0" in (a, b) or genotype in NO_CALL_GENOTYPES:
        reading.no_calls += 1
        reading.uncalled.append((rsid, "--"))
        return
    if any(code in genotype for code in INDEL_CODES) or "-" in genotype:
        reading.indels += 1
        reading.uncalled.append((rsid, "DI"))
        return
    if any(base not in _BASES for base in genotype):
        reading.malformed += 1
        return
    if rsid in reading.genotypes:
        reading.duplicated += 1
        return
    reading.genotypes[rsid] = genotype


def plink_bed_genotypes(
    bed: bytes,
    bim_lines: Iterable[Any],
    fam_lines: Iterable[Any],
    sample: Optional[str] = None,
) -> ArrayReading:
    """One sample's genotypes out of a binary PLINK fileset.

    Each variant takes ceil(samples / 4) bytes and each sample two bits, lowest first:
    00 is homozygous for the `.bim`'s first allele (column 5), 11 homozygous for its
    second (column 6), 10 heterozygous and 01 missing. Allele code 0 means the allele is
    unknown, so a genotype naming it is a no-call.
    """
    samples = _fam_samples(fam_lines)
    which = _pick_sample(samples, sample)
    if bed[:2] != PLINK_BED_MAGIC or len(bed) < 3:
        raise PlinkError("The .bed file is not a PLINK binary genotype file.")
    if bed[2] != 1:
        raise PlinkError(
            "The .bed file is in sample-major order, which only PLINK 0.99 wrote. "
            "Rewrite it with `plink --bfile <name> --make-bed --out <new name>`."
        )
    per_variant = (len(samples) + 3) // 4
    variants = [str(raw).split() for raw in bim_lines if str(raw).strip()]
    if len(bed) != 3 + per_variant * len(variants):
        raise PlinkError(
            f"The .bed file holds {len(bed) - 3:,} bytes of genotypes, and the .bim "
            f"({len(variants):,} variants) and .fam ({len(samples):,} samples) call for "
            f"{per_variant * len(variants):,}. The three files are not one fileset."
        )
    reading = ArrayReading(vendor_shape="plink", strand="unknown", samples=samples)
    byte_in_variant, shift = divmod(which, 4)
    shift *= 2
    for index, fields in enumerate(variants):
        if len(fields) < 6:
            reading.total += 1
            reading.malformed += 1
            continue
        code = (bed[3 + index * per_variant + byte_in_variant] >> shift) & 0b11
        first, second = fields[4], fields[5]
        if code == 0b01:
            _plink_call(reading, fields[1], "0", "0")
        elif code == 0b00:
            _plink_call(reading, fields[1], first, first)
        elif code == 0b10:
            _plink_call(reading, fields[1], first, second)
        else:
            _plink_call(reading, fields[1], second, second)
    return reading


def plink_ped_genotypes(
    ped_lines: Iterable[Any],
    map_lines: Iterable[Any],
    sample: Optional[str] = None,
) -> ArrayReading:
    """One sample's genotypes out of a text PLINK fileset (`.ped` with its `.map`).

    A `.ped` line is six columns (family, individual, father, mother, sex, phenotype)
    and then two allele columns per `.map` variant, in `.map` order. Alleles written as
    numbers (`--recode 12`, `--allele1234`) name no base for certain and are refused.
    """
    variants = [str(raw).split() for raw in map_lines if str(raw).strip()]
    # A line too short to name a sample is no sample's row; dropping it from the rows
    # too keeps rows[i] the row of samples[i].
    rows = [str(raw).split() for raw in ped_lines]
    rows = [row for row in rows if len(row) >= 2]
    samples = [row[1] for row in rows]
    which = _pick_sample(samples, sample)
    row = rows[which]
    if len(row) != 6 + 2 * len(variants):
        raise PlinkError(
            f"The .ped line for {samples[which]!r} has {len(row) - 6:,} allele columns "
            f"and the .map lists {len(variants):,} variants, which need "
            f"{2 * len(variants):,}. The two files are not one fileset."
        )
    alleles = row[6:]
    if alleles and all(a in {"0", "1", "2", "3", "4"} for a in alleles):
        raise PlinkError(
            "The .ped file writes its alleles as numbers rather than bases, so which "
            "base each one is cannot be known. Export it with letters "
            "(`plink --file <name> --recode --out <new name>`)."
        )
    reading = ArrayReading(vendor_shape="plink", strand="unknown", samples=samples)
    for index, fields in enumerate(variants):
        if len(fields) < 2:
            reading.total += 1
            reading.malformed += 1
            continue
        _plink_call(reading, fields[1], alleles[2 * index], alleles[2 * index + 1])
    return reading


def genotype_table_text(reading: ArrayReading, vendor: str, source: str = "") -> str:
    """A reading written back out as a table this module reads, banner first.

    Used where an upload had to be unpacked before it could be read: a PLINK fileset, an
    archive's member, one sample of a multi-sample report. The banner carries the vendor
    and the strand, so the conversion names the source and knows whether the file's
    strand still has to be established. No-call and indel-coded rows are written back so
    the conversion counts them the same as the original. Chromosome and position are
    written as `.`: nothing reads them.
    """
    safe = " ".join(str(source).split())[:200]
    out = [
        f"# {TABLE_BANNER} vendor={vendor} strand={reading.strand}",
        f"# Unpacked by ZaroPGx from {safe}" if safe else "# Unpacked by ZaroPGx",
        "# rsid\tchromosome\tposition\tgenotype",
    ]
    for rsid, genotype in reading.genotypes.items():
        out.append(f"{rsid}\t.\t.\t{genotype}")
    for rsid, genotype in reading.uncalled:
        out.append(f"{rsid}\t.\t.\t{genotype}")
    return "\n".join(out) + "\n"


@dataclass(frozen=True)
class Position:
    """One PharmCAT position, as its own VCF states it."""

    chrom: str
    pos: int
    ref: str
    alts: Tuple[str, ...]
    gene: str


def positions_by_rsid(lines: Iterable[Any]) -> Dict[str, Position]:
    """``pharmcat_positions.vcf`` indexed by rs identifier.

    PharmCAT's list is the authority for where a position is and which allele is the
    reference there, so the chip is read onto it rather than the other way round. A
    record with no usable ID is skipped: it cannot be reached from a chip at all, and
    208 of the 1,226 are in that case.

    The first record for an rsID wins. PharmCAT's list does not repeat one today; if a
    release ever did, taking the first is stable and taking the last would make the
    mapping depend on file order.
    """
    found: Dict[str, Position] = {}
    for raw in lines:
        line = str(raw).rstrip("\r\n")
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 8:
            continue
        rsid = fields[2].strip()
        if not rsid.lower().startswith("rs") or rsid in found:
            continue
        gene = ""
        for entry in fields[7].split(";"):
            key, _, value = entry.partition("=")
            if key.strip() == "PX":
                gene = value.strip()
        try:
            position = int(fields[1])
        except (TypeError, ValueError):
            continue
        found[rsid] = Position(
            chrom=fields[0].strip(),
            pos=position,
            ref=fields[3].strip(),
            alts=tuple(a.strip() for a in fields[4].split(",") if a.strip()),
            gene=gene,
        )
    return found


@dataclass
class MappedRecords:
    """The chip's genotypes on PharmCAT's positions, and what did not map."""

    #: (rsid, position, genotype). The rsID is kept so the VCF's ID column carries it:
    #: it is how this lane mapped the row in the first place, and a reader checking a
    #: surprising call needs to find the chip row it came from.
    records: List[Tuple[str, Position, str]] = field(default_factory=list)
    off_panel: int = 0
    unmappable: List[str] = field(default_factory=list)
    genes: Dict[str, int] = field(default_factory=dict)
    #: Positions read on the opposite strand and complemented (unknown-strand files).
    strand_flipped: int = 0
    #: A/T and C/G positions left out because the file's strand was not established:
    #: their bases read the same on both strands, so no data can say which one it is.
    strand_ambiguous: List[str] = field(default_factory=list)


_COMPLEMENT = str.maketrans("ACGT", "TGCA")
#: Non-palindromic positions an unknown-strand file must show, every one on the plus
#: strand, before its palindromic positions are read as plus strand too. A file on
#: Illumina's TOP strand flips about half of them, so ten unflipped in a row by chance
#: is a one-in-a-thousand event.
MIN_STRAND_EVIDENCE = 10


def _palindromic(position: Position) -> bool:
    bases = {position.ref, *position.alts} & _BASES
    return any(base.translate(_COMPLEMENT) in bases for base in bases)


def _allele_indices(genotype: str, position: Position) -> List[int]:
    indices: List[int] = []
    for base in genotype:
        if base == position.ref:
            indices.append(0)
        elif base in position.alts:
            indices.append(position.alts.index(base) + 1)
        else:
            return []
    return indices


def map_to_positions(
    genotypes: Dict[str, str], by_rsid: Dict[str, Position], strand: str = "plus"
) -> MappedRecords:
    """Translate each chip genotype into a GT against PharmCAT's own alleles.

    A base equal to the record's REF is allele 0; one equal to an ALT is its 1-based
    index; anything else makes the whole genotype UNMAPPABLE and the position is left
    out, named in ``unmappable``. That last case is the honest home for a strand problem
    or a base PharmCAT's record does not list -- forcing it onto the nearest allele would
    be inventing a genotype, and dropping it silently would hide a systematic strand
    error behind a thin result.

    ``strand`` is what the file is known to report. Every consumer vendor reports the
    plus strand, and for them nothing is complemented: a base PharmCAT's record does not
    list is unmappable, exactly as before. A file whose strand is NOT known -- a PLINK
    fileset, an Illumina report in Forward or Top alleles -- is read on either strand:

    * At a position whose alleles are not complements of each other, a genotype that
      matches only once complemented is complemented, and counted. Nothing else explains
      bases that are exactly the complement of the record's alleles.
    * At an A/T or C/G position the two strands read the same, so the data cannot say
      which one it was reported on. Those are kept only when the file has shown at least
      ``MIN_STRAND_EVIDENCE`` other positions and not one of them needed complementing;
      otherwise they are left out and named, because reading one on the wrong strand
      swaps reference and variant without any sign that it happened.

    ``off_panel`` counts chip rows that are not PharmCAT positions at all, which is most
    of a 600,000-row export and is not a problem; it is reported so the numbers add up.
    """
    mapped = MappedRecords()
    either_strand = strand != "plus"
    deferred: List[Tuple[str, Position, str]] = []
    checked = 0
    for rsid, genotype in genotypes.items():
        position = by_rsid.get(rsid)
        if position is None:
            mapped.off_panel += 1
            continue
        if either_strand and _palindromic(position):
            deferred.append((rsid, position, genotype))
            continue
        indices = _allele_indices(genotype, position)
        if indices:
            checked += 1
        elif either_strand:
            indices = _allele_indices(genotype.translate(_COMPLEMENT), position)
            if indices:
                checked += 1
                mapped.strand_flipped += 1
        if not indices:
            mapped.unmappable.append(rsid)
            continue
        mapped.records.append(
            (rsid, position, "/".join(str(i) for i in sorted(indices)))
        )

    plus_shown = mapped.strand_flipped == 0 and checked >= MIN_STRAND_EVIDENCE
    for rsid, position, genotype in deferred:
        if not plus_shown:
            mapped.strand_ambiguous.append(rsid)
            continue
        indices = _allele_indices(genotype, position)
        if not indices:
            mapped.unmappable.append(rsid)
            continue
        mapped.records.append(
            (rsid, position, "/".join(str(i) for i in sorted(indices)))
        )

    for _rsid, position, _call in mapped.records:
        if position.gene:
            mapped.genes[position.gene] = mapped.genes.get(position.gene, 0) + 1
    mapped.records.sort(key=lambda r: (r[1].chrom, r[1].pos))
    mapped.unmappable.sort()
    mapped.strand_ambiguous.sort()
    return mapped


def vcf_text(
    mapped: MappedRecords,
    contig_lengths: Dict[str, int],
    sample: str = "SAMPLE",
) -> str:
    """The records as a single-sample GRCh38 VCF, header and all.

    Contig records carry lengths because PharmCAT's preprocessor normalizes against the
    reference and GATK reads the dictionary; only the contigs actually used are declared,
    so the header stays short instead of carrying GRCh38's ~3,400.

    No ``##ZaroPGx_`` coverage lines are written here. Those vouch for absence being
    MEASURED, and a chip measures nothing at a position it does not carry -- claiming
    otherwise is the exact fabrication this lane exists to avoid.
    """
    used: List[str] = []
    for _, position, _call in mapped.records:
        if position.chrom not in used:
            used.append(position.chrom)
    out = [
        "##fileformat=VCFv4.2",
        '##FILTER=<ID=PASS,Description="All filters passed">',
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "##source=ZaroPGx consumer array, mapped by rs identifier onto "
        "PharmCAT's positions",
    ]
    for contig in used:
        length = contig_lengths.get(contig)
        out.append(
            f"##contig=<ID={contig},length={length},assembly=GRCh38>"
            if length
            else f"##contig=<ID={contig},assembly=GRCh38>"
        )
    out.append(
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + (sample or "SAMPLE")
    )
    for rsid, position, call in mapped.records:
        alt = ",".join(position.alts) if position.alts else "."
        out.append(
            "\t".join(
                (
                    position.chrom,
                    str(position.pos),
                    rsid or ".",
                    position.ref,
                    alt,
                    ".",
                    "PASS",
                    ".",
                    "GT",
                    call,
                )
            )
        )
    return "\n".join(out) + "\n"
