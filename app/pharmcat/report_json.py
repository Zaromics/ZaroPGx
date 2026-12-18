"""Unified PharmCAT report.json gene walkers.

PharmCAT has emitted two live ``genes`` shapes:

* **nested** — ``genes → {CPIC|DPWG|FDA} → gene_symbol → gene_data`` (≤2.x)
* **flat** — ``genes → gene_symbol → gene_data`` (3.x / 3.4.0)

``normalize_pharmcat_results`` and ``PharmCATParser._parse_genes`` used to sniff
and walk these independently. All format detection, gene iteration, and
``sourceDiplotypes`` extraction belongs here so Wave 4 unification has a
single contract under test.

``validate_report`` (BACKLOG 265) is the standing gate over both: it records
which PharmCAT version produced a payload and checks the structures the walkers
actually depend on, so a future shape change is rejected instead of silently
yielding an empty report.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

FormatName = Literal["nested", "flat", "empty"]

GUIDELINE_SOURCES = frozenset({"CPIC", "DPWG", "FDA"})
_GENE_SHAPE_KEYS = frozenset(
    {
        "geneSymbol",
        "sourceDiplotypes",
        "recommendationDiplotypes",
        "alleleDefinitionVersion",
        # A gene block carries the positions its matcher read; a guideline source
        # carries gene symbols and nothing else. Without this a payload holding only
        # variants and a callSource was read as a source bucket, and every gene under
        # it disappeared -- which is what app/reports/pharmcat_variants.py hit when it
        # moved onto this walker.
        "variants",
    }
)


@dataclass(frozen=True)
class GeneBlock:
    """One gene payload, the guideline source it was attributed to, and how it
    was called.

    ``source`` is the guideline bucket (nested shape) or ``phenotypeSource``
    (flat shape), and is ``None`` when the run recorded none -- never invented.
    ``call_source`` is PharmCAT's ``callSource``: ``MATCHER`` when its own Named
    Allele Matcher produced the diplotype, ``OUTSIDE`` for a supplied outside
    call, ``NONE`` when no call was made.
    """

    gene_symbol: str
    gene_data: Dict[str, Any]
    source: Optional[str]
    call_source: Optional[str] = None


def detect_format(genes_section: Optional[Mapping[str, Any]]) -> FormatName:
    """Return ``nested``, ``flat``, or ``empty`` for a PharmCAT ``genes`` object."""
    if not genes_section:
        return "empty"

    first_key = next(iter(genes_section.keys()))
    if first_key in GUIDELINE_SOURCES:
        return "nested"

    first_value = genes_section.get(first_key)
    if isinstance(first_value, dict) and _GENE_SHAPE_KEYS.intersection(first_value):
        return "flat"

    # Ambiguous non-guideline top keys without gene fields → treat as nested
    # source buckets (matches PharmCATParser's historical fallback).
    return "nested"


def iter_gene_blocks(
    genes_section: Optional[Mapping[str, Any]],
) -> Iterator[GeneBlock]:
    """Yield a ``GeneBlock`` for every gene in either shape."""
    fmt = detect_format(genes_section)
    if fmt == "empty" or genes_section is None:
        return

    if fmt == "flat":
        for gene_symbol, gene_data in genes_section.items():
            if not isinstance(gene_data, dict):
                continue
            # PharmCAT 3.x emits phenotypeSource=None. Report that as unknown --
            # defaulting to "CPIC" fabricated a guideline attribution and
            # destroyed callSource downstream (BACKLOG 28 + 216).
            yield GeneBlock(
                gene_symbol,
                gene_data,
                gene_data.get("phenotypeSource"),
                gene_data.get("callSource"),
            )
        return

    # nested
    for source, genes in genes_section.items():
        if not isinstance(genes, dict):
            continue
        for gene_symbol, gene_data in genes.items():
            if not isinstance(gene_data, dict):
                continue
            yield GeneBlock(gene_symbol, gene_data, source, gene_data.get("callSource"))


def iter_unannotated_gene_blocks(calls: Any) -> Iterator[GeneBlock]:
    """Yield a ``GeneBlock`` for each of PharmCAT's ``unannotatedGeneCalls``.

    Genes PharmCAT calls but holds no guideline annotation for (3.4: F2 and F5),
    in the same shape as a ``genes`` entry. Read nowhere before, so a report named
    them among the genes examined without a call -- while the Executive Summary,
    from PharmCAT's TSV, listed the same genes as called. ``source`` is ``None``:
    no guideline covers them.
    """
    if not isinstance(calls, list):
        return
    for call in calls:
        if isinstance(call, dict) and call.get("geneSymbol"):
            yield GeneBlock(call["geneSymbol"], call, None, call.get("callSource"))


def recommendation_call_for_display(
    source_count: int, recommendation: Any
) -> Optional[Mapping[str, Any]]:
    """The recommendation diplotype to show in place of the source call, or None.

    The report shows PharmCAT's ``sourceDiplotypes`` call (440), except when it is
    not one diplotype. On unphased DPYD PharmCAT lists each allele it found as its
    own "Indeterminate" entry, then combines them into the single
    ``recommendationDiplotypes`` entry its dosing guidance uses: on 30x NA12878,
    c.1601G>A (*4) and c.1627A>G (*5) became "c.1601G>A (*4)/c.1627A>G (*5)", a
    Normal Metabolizer with activity score 2.0. Showing the first source entry put
    "c.1601G>A (*4), Indeterminate" in the gene table, above Normal Metabolizer
    guidance in the same report. A blank or Unknown recommendation is not a call.
    """
    if source_count == 1 or not isinstance(recommendation, (list, tuple)):
        return None
    if len(recommendation) != 1 or not isinstance(recommendation[0], Mapping):
        return None
    label = str(recommendation[0].get("label") or "").strip()
    if not label or label.lower().startswith("unknown"):
        return None
    return recommendation[0]


# Above this many candidates a table cell names the first and counts the rest
# (``diplotype_display``); the full list goes with the gene's note.
UNRESOLVED_SHOWN = 3


# How PharmCAT writes "no phenotype" for one candidate (SLCO1B1's "n/a").
_NO_PHENOTYPE = frozenset({"", "n/a", "na", "unknown", "none", "-", ".", "no result"})


def diplotype_phenotype(diplotype: Any) -> str:
    """A PharmCAT diplotype's phenotype as one statement: every entry of its
    ``phenotypes``, in PharmCAT's order, joined with ", "; "" when it has none.

    PharmCAT 3.4 gives a diplotype one phenotype for every gene but HLA-B, which
    gets one result per risk allele it screens, always *15:02, *57:01, *58:01:
    ["*15:02 negative", "*57:01 positive", "*58:01 negative"]. The stored
    diplotype rows kept the first, so a *57:01 or *58:01 carrier's HLA-B read
    "*15:02 negative" in the gene table, the Executive Summary and the FHIR
    export: a clean result beside abacavir or allopurinol guidance that says
    otherwise. The results hold at once, so they are joined with ", ", not
    " or ", which is how the report names candidates PharmCAT could not choose
    between (``unresolved_call``).
    """
    if not isinstance(diplotype, Mapping):
        return ""
    phenotypes = diplotype.get("phenotypes")
    if not isinstance(phenotypes, (list, tuple)):
        phenotypes = [phenotypes]
    return ", ".join(
        str(p).strip() for p in phenotypes if p is not None and str(p).strip()
    )


def _either(values: Sequence[str]) -> str:
    """One value if every candidate has it, else each distinct one, in order."""
    distinct: List[str] = []
    for value in values:
        value = "Unknown" if value.strip().lower() in _NO_PHENOTYPE else value.strip()
        if value not in distinct:
            distinct.append(value)
    return " or ".join(distinct)


def _score(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def unresolved_call(diplotypes: Any) -> Optional[Dict[str, Any]]:
    """PharmCAT's candidates for a call it could not narrow to one diplotype, as one
    call: every candidate, and a phenotype or activity score only as far as all of
    them agree. None for fewer than two candidates.

    An unphased file can leave several diplotypes that fit it equally well, each
    with its own phenotype and guidance; a variant-only VCF run without
    --missing-to-ref leaves many (test_data/pharmcat.unphased.example.vcf, four
    heterozygous sites: CYP2B6 any of 15, all Intermediate Metabolizer; SLCO1B1 any
    of 6, Decreased or Poor Function). Both report lanes showed the first candidate
    as the call ("SLCO1B1 *1/*15, Decreased Function"), and the Executive Summary
    printed PharmCAT's TSV cells raw, cut at the first "/".
    PharmCAT's own combined call, where it makes one (unphased DPYD), comes first:
    ``recommendation_call_for_display``.
    """
    if not isinstance(diplotypes, (list, tuple)):
        return None
    candidates: List[Dict[str, Any]] = []
    for entry in diplotypes:
        if not isinstance(entry, Mapping):
            continue
        label = str(entry.get("label") or "").strip()
        if not label or label.lower().startswith("unknown"):
            continue
        if any(c["diplotype"] == label for c in candidates):
            continue
        phenotype = diplotype_phenotype(entry)
        candidates.append(
            {
                "diplotype": label,
                "phenotype": (
                    "Unknown"
                    if phenotype.strip().lower() in _NO_PHENOTYPE
                    else phenotype.strip()
                ),
                "activity_score": _score(entry.get("activityScore")),
            }
        )
    if len(candidates) < 2:
        return None
    labels = [c["diplotype"] for c in candidates]
    scores = {c["activity_score"] for c in candidates}
    shown = (
        " or ".join(labels)
        if len(labels) <= UNRESOLVED_SHOWN
        else f"{labels[0]} or {len(labels) - 1} other possible diplotypes"
    )
    return {
        "diplotype": " or ".join(labels),
        "diplotype_display": shown,
        "phenotype": _either([c["phenotype"] for c in candidates]),
        "activity_score": next(iter(scores)) if len(scores) == 1 else None,
        "diplotype_candidates": candidates,
    }


def extract_display_call(gene_data: Mapping[str, Any]) -> Dict[str, Any]:
    """The diplotype/phenotype/activity the report shows for a gene block: the
    source call; the recommendation call when the source is not one diplotype
    (``recommendation_call_for_display``); else every candidate
    (``unresolved_call``)."""
    source = gene_data.get("sourceDiplotypes")
    recommendation = recommendation_call_for_display(
        len(source) if isinstance(source, list) else 0,
        gene_data.get("recommendationDiplotypes"),
    )
    if recommendation is not None:
        return extract_source_call({"sourceDiplotypes": [recommendation]})
    unresolved = unresolved_call(source)
    if unresolved is not None:
        return unresolved
    return extract_source_call(gene_data)


def extract_source_call(gene_data: Mapping[str, Any]) -> Dict[str, Any]:
    """Pull the primary display diplotype/phenotype/activity from a gene block.

    Uses ``sourceDiplotypes`` (PharmCAT's displayed / "real" call). Defaults match
    the historical empty-list behavior of the old recommendation helper.
    """
    diplotype = "Unknown/Unknown"
    phenotype = "Unknown"
    activity_score = None

    src_list = gene_data.get("sourceDiplotypes")
    if not isinstance(src_list, list) or not src_list:
        return {
            "diplotype": diplotype,
            "phenotype": phenotype,
            "activity_score": activity_score,
        }

    src = src_list[0]
    if not isinstance(src, dict):
        return {
            "diplotype": diplotype,
            "phenotype": phenotype,
            "activity_score": activity_score,
        }

    if "label" in src:
        diplotype = src["label"]

    if "phenotypes" in src:
        phenotype = diplotype_phenotype(src)

    if "activityScore" in src:
        activity_score = src["activityScore"]

    return {
        "diplotype": diplotype,
        "phenotype": phenotype,
        "activity_score": activity_score,
    }


def annotation_genes(annotation: Any) -> List[str]:
    """The genes a drug annotation's recommendation rests on, in PharmCAT's order.

    ``lookupKey`` names them -- the genes whose calls the recommendation was looked
    up by: CPIC sertraline's is CYP2B6 and CYP2C19. PharmCAT 3 writes it as a list
    of one-entry-per-gene dicts, older releases as a dict. Where it is empty (CPIC
    warfarin, a dosing algorithm over CYP2C9, CYP4F2 and VKORC1) the genes are
    those of its ``genotypes``. Taking only the first, as both report lanes did,
    filed 30 of 30x NA12878's 246 annotations under one of their genes.
    """
    if not isinstance(annotation, Mapping):
        return []
    genes: List[str] = []

    def add(gene: Any) -> None:
        if isinstance(gene, str) and gene.strip() and gene.strip() not in genes:
            genes.append(gene.strip())

    lookup_key = annotation.get("lookupKey")
    for entry in lookup_key if isinstance(lookup_key, list) else [lookup_key]:
        if isinstance(entry, Mapping):
            for gene in entry:
                add(gene)
    if genes:
        return genes
    for genotype in annotation.get("genotypes") or []:
        if isinstance(genotype, Mapping):
            for diplotype in genotype.get("diplotypes") or []:
                if isinstance(diplotype, Mapping):
                    add(diplotype.get("gene"))
    if genes:
        return genes
    phenotypes = annotation.get("phenotypes")
    if isinstance(phenotypes, Mapping):
        for gene in phenotypes:
            add(gene)
    return genes


def annotation_conditions(annotation: Any) -> List[Tuple[str, str, List[str]]]:
    """(gene, phenotype, diplotypes) for each gene a PharmCAT annotation was looked
    up by, in annotation_genes order: the candidates it covers and their phenotype.

    For a call PharmCAT could not narrow to one diplotype it writes one annotation
    per phenotype the candidates could have, listing the candidates that share it:
    CPIC simvastatin for an unphased SLCO1B1 is one recommendation for "Decreased
    Function" (*1/*15, *1/*45, *1/*47) and another for "Poor Function".
    """
    if not isinstance(annotation, Mapping):
        return []
    found: Dict[str, Tuple[List[str], List[str]]] = {}
    for genotype in annotation.get("genotypes") or []:
        if not isinstance(genotype, Mapping):
            continue
        for diplotype in genotype.get("diplotypes") or []:
            if not isinstance(diplotype, Mapping):
                continue
            gene = str(diplotype.get("gene") or "").strip()
            if not gene:
                continue
            labels, phenotypes = found.setdefault(gene, ([], []))
            label = str(diplotype.get("label") or "").strip()
            if label and label not in labels:
                labels.append(label)
            # One diplotype's results hold together; only the candidates' are
            # alternatives. HLA-B's three were joined with " or " here.
            phenotype = diplotype_phenotype(diplotype)
            if phenotype and phenotype not in phenotypes:
                phenotypes.append(phenotype)
    return [
        (gene, " or ".join(found[gene][1]), found[gene][0])
        for gene in annotation_genes(annotation)
        if gene in found
    ]


def _clean(value: Any) -> Optional[str]:
    """Return a stripped string, or ``None`` for absent/blank values."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def extract_matcher_metadata(
    report: Optional[Mapping[str, Any]],
) -> Dict[str, Optional[str]]:
    """Pull run-derived provenance out of a PharmCAT ``report.json`` payload.

    Three independent facts, each ``None`` when the run did not emit it:

    * ``genome_build`` -- ``matcherMetadata.genomeBuild`` (e.g. ``GRCh38.p14``)
    * ``named_allele_matcher_version`` -- ``matcherMetadata.namedAlleleMatcherVersion``
    * ``data_version`` -- top-level ``dataVersion`` (the guideline data release)

    ``matcherMetadata`` first appears in PharmCAT 3.4.0; v2-shaped reports carry
    ``dataVersion`` only. Callers must render each fact conditionally rather
    than substituting a placeholder.
    """
    if not isinstance(report, Mapping):
        return {
            "genome_build": None,
            "named_allele_matcher_version": None,
            "data_version": None,
        }

    matcher = report.get("matcherMetadata")
    if not isinstance(matcher, Mapping):
        matcher = {}

    return {
        "genome_build": _clean(matcher.get("genomeBuild")),
        "named_allele_matcher_version": _clean(
            matcher.get("namedAlleleMatcherVersion")
        ),
        "data_version": _clean(report.get("dataVersion")),
    }


# ===========================================================================
# 265 -- version tracking + structure validation
# ===========================================================================

#: PharmCAT ``major.minor`` series this parser has been shown to handle, each
#: mapped to the payload that proves it.  Membership is evidence, not
#: aspiration: every entry below was checked by walking a real report.json of
#: that version and confirming the walkers extract every gene the file
#: contains.  Patch releases inside a listed series are *assumed* compatible.
#: That is a deliberate trade, not a verified fact -- no two patch releases of
#: one series have ever been compared here, because the repo has only ever held
#: one payload per series.  Pinning exact versions instead would flag 3.4.1 and
#: every subsequent point release, and a warning that fires on routine bumps is
#: a warning nobody reads.  The structural checks below are what actually
#: protect the parse, and they run on every payload regardless of version.
#:
#: When you bump ``PHARMCAT_VERSION`` in ``compose.yml``, regenerate a fixture
#: and add the series here.  Until you do, runs are annotated as unverified.
SUPPORTED_VERSION_SERIES: Dict[Tuple[int, int], str] = {
    (2, 15): "test_data/pharmcat.example.report.json (v2.15.4-20-g7f763d7c, nested)",
    (3, 0): (
        "dev-notes/pharmcat-json-postgres/example_pgx_pharmcat.json "
        "(3.0.1, nested -- untracked, verified by hand)"
    ),
    (3, 1): "data/reports -- 18 real runs (3.1.1, flat)",
    (3, 2): "data/reports -- 1 real run (3.2.0, flat)",
    (3, 3): (
        "shipped in the 0.2.7 image line (bb47abc 3.2.0->3.3.0, superseded by "
        "87dda76 three days later); A/B-verified at the time, no payload retained"
    ),
    (3, 4): "test_data/pharmcat.example.v340.report.json + 5 real runs (3.4.0, flat)",
    (3, 5): "test_data/pharmcat.example.v351.report.json (3.5.1, flat)",
}

# ``v2.15.4-20-g7f763d7c``, ``3.4.0``, ``v3.5.0-SNAPSHOT`` -- take the leading
# numeric triple and ignore any git-describe / qualifier tail.
_VERSION_RE = re.compile(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?")

Severity = Literal["error", "warning"]

#: Cap on repeated drug-spine complaints; a shape change breaks hundreds of
#: entries identically and the log line has to stay readable.
_MAX_REPORTED_DRUG_ISSUES = 5


@dataclass(frozen=True)
class SchemaIssue:
    """One finding about a ``report.json`` payload."""

    severity: Severity
    code: str
    message: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"[{self.severity}] {self.code}: {self.message}"


@dataclass(frozen=True)
class ValidationResult:
    """What ``validate_report`` learned about one payload.

    ``ok`` is false only when an *error* was raised -- warnings (an unverified
    PharmCAT version, a run that called no genes) are advisory and must not
    stop an analysis.
    """

    version: Optional[str]
    version_series: Optional[Tuple[int, int]]
    version_supported: bool
    detected_format: FormatName
    gene_entry_count: int
    gene_block_count: int
    issues: Tuple[SchemaIssue, ...] = field(default=())

    @property
    def errors(self) -> Tuple[SchemaIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> Tuple[SchemaIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        head = (
            f"PharmCAT report.json: version={self.version or 'unknown'} "
            f"format={self.detected_format} "
            f"genes={self.gene_block_count}/{self.gene_entry_count}"
        )
        if not self.issues:
            return head + " -- ok"
        return head + " -- " + "; ".join(str(i) for i in self.issues)


class PharmCATSchemaError(ValueError):
    """A ``report.json`` whose structure the parser cannot honestly read."""

    def __init__(self, result: ValidationResult) -> None:
        super().__init__(result.summary())
        self.result = result


def parse_pharmcat_version(raw: Any) -> Optional[Tuple[int, int, int]]:
    """Return ``(major, minor, patch)`` from a ``pharmcatVersion`` string.

    ``None`` when the value is absent or carries no leading numeric version --
    a missing version is a fact to report, never a guess to fill in.
    """
    if not isinstance(raw, str):
        return None
    match = _VERSION_RE.match(raw)
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def _is_gene_like(value: Any) -> bool:
    """True when a mapping carries at least one field only a gene block has."""
    return isinstance(value, Mapping) and bool(_GENE_SHAPE_KEYS.intersection(value))


def _scan_genes(genes_section: Mapping[str, Any]) -> Tuple[int, List[str]]:
    """Count the gene entries a payload *contains*, independent of the walker.

    Deliberately does not call :func:`iter_gene_blocks`: the whole point is a
    second opinion.  If this scan can see genes the walker cannot reach, the
    walker has fallen behind the format -- which is exactly the silent
    degradation 265 exists to catch.

    Returns ``(expected_gene_count, unrecognised_top_level_keys)``.
    """
    expected = 0
    unrecognised: List[str] = []

    for key, value in genes_section.items():
        if _is_gene_like(value):  # flat: genes -> symbol -> gene_data
            expected += 1
            continue
        if isinstance(value, Mapping):
            if not value:
                # An empty guideline bucket: recognized, holds nothing. ZaroPGx
                # builds exactly this itself as the TSV fallback seed
                # (upload_router.py:588), so it is not a broken shape.
                continue
            nested = sum(1 for child in value.values() if _is_gene_like(child))
            if nested:  # nested: genes -> SOURCE -> symbol -> gene_data
                expected += nested
                continue
        unrecognised.append(str(key))

    return expected, unrecognised


def _check_gene_payloads(blocks: List[GeneBlock], issues: List[SchemaIssue]) -> None:
    """Check the gene blocks themselves, not just that they were reachable.

    Counting containers is not enough.  A rename of ``sourceDiplotypes`` --
    by far the likeliest upstream change, and the field every downstream
    consumer reads -- leaves the container counts matching exactly while every
    diplotype silently disappears.  So look at the payload.
    """
    total = len(blocks)
    missing_diplotypes: List[str] = []
    mistyped_diplotypes: List[str] = []
    mismatched_symbols: List[str] = []

    for block in blocks:
        if "sourceDiplotypes" not in block.gene_data:
            missing_diplotypes.append(block.gene_symbol)
        elif not isinstance(block.gene_data["sourceDiplotypes"], list):
            mistyped_diplotypes.append(block.gene_symbol)

        symbol = block.gene_data.get("geneSymbol")
        if isinstance(symbol, str) and symbol != block.gene_symbol:
            mismatched_symbols.append(f"{block.gene_symbol}!={symbol}")

    if mistyped_diplotypes:
        # _parse_diplotypes iterates it and calls .get on each element; a
        # mapping there yields str keys and an AttributeError mid-write.
        issues.append(
            SchemaIssue(
                "error",
                "genes.source_diplotypes_not_a_list",
                f"'sourceDiplotypes' is not a list on "
                f"{len(mistyped_diplotypes)}/{total} genes: "
                f"{sorted(mistyped_diplotypes)[:8]}",
            )
        )

    if missing_diplotypes:
        if len(missing_diplotypes) == total:
            issues.append(
                SchemaIssue(
                    "error",
                    "genes.no_source_diplotypes",
                    f"not one of the {total} gene blocks carries "
                    f"'sourceDiplotypes' -- every diplotype, phenotype and "
                    f"activity score would be dropped and every gene would "
                    f"render as Unknown/Unknown",
                )
            )
        else:
            issues.append(
                SchemaIssue(
                    "warning",
                    "genes.some_source_diplotypes_missing",
                    f"{len(missing_diplotypes)}/{total} gene blocks carry no "
                    f"'sourceDiplotypes': {sorted(missing_diplotypes)[:8]}",
                )
            )

    if mismatched_symbols:
        if len(mismatched_symbols) == total:
            issues.append(
                SchemaIssue(
                    "error",
                    "genes.symbol_mismatch",
                    f"every gene block's 'geneSymbol' disagrees with the key it "
                    f"is filed under -- the walk is one level off and genes "
                    f"would be stored under the wrong symbol: "
                    f"{sorted(mismatched_symbols)[:8]}",
                )
            )
        else:
            issues.append(
                SchemaIssue(
                    "warning",
                    "genes.some_symbols_mismatch",
                    f"{len(mismatched_symbols)}/{total} gene blocks disagree "
                    f"with the key they are filed under: "
                    f"{sorted(mismatched_symbols)[:8]}",
                )
            )


def _check_genes(
    report: Mapping[str, Any], issues: List[SchemaIssue]
) -> Tuple[FormatName, int, int]:
    """Validate the ``genes`` section. Returns (format, entries seen, blocks)."""
    if "genes" not in report:
        issues.append(
            SchemaIssue(
                "error",
                "genes.missing",
                "report has no 'genes' section -- this is not a PharmCAT report.json",
            )
        )
        return "empty", 0, 0

    genes_section = report.get("genes")
    if genes_section is None:
        issues.append(
            SchemaIssue("warning", "genes.empty", "'genes' is null; no genes called")
        )
        return "empty", 0, 0

    if not isinstance(genes_section, Mapping):
        issues.append(
            SchemaIssue(
                "error",
                "genes.not_a_mapping",
                f"'genes' is {type(genes_section).__name__}, expected an object "
                f"keyed by gene symbol (flat) or guideline source (nested)",
            )
        )
        return "empty", 0, 0

    if not genes_section:
        issues.append(
            SchemaIssue("warning", "genes.empty", "'genes' is empty; no genes called")
        )
        return "empty", 0, 0

    expected, unrecognised = _scan_genes(genes_section)
    detected = detect_format(genes_section)
    gene_blocks = list(iter_gene_blocks(genes_section))
    blocks = len(gene_blocks)

    if expected == 0 and not unrecognised:
        # Every entry was a recognized-but-empty bucket: a run that called no
        # genes, which is the same fact as ``genes: {}`` and equally advisory.
        issues.append(
            SchemaIssue(
                "warning",
                "genes.empty",
                f"'genes' holds only empty buckets "
                f"({sorted(genes_section)[:8]}); no genes called",
            )
        )
        return detected, 0, blocks

    if expected == 0:
        issues.append(
            SchemaIssue(
                "error",
                "genes.unrecognised_shape",
                f"'genes' has {len(genes_section)} entries but none match either "
                f"known PharmCAT shape (flat genes->symbol, or nested "
                f"genes->source->symbol); keys: {sorted(genes_section)[:8]}",
            )
        )
    elif unrecognised:
        issues.append(
            SchemaIssue(
                "warning",
                "genes.partial_shape",
                f"'genes' entries not recognized as gene data or guideline "
                f"buckets, and therefore not parsed: {sorted(unrecognised)[:8]}",
            )
        )

    if expected > 0 and blocks == 0:
        issues.append(
            SchemaIssue(
                "error",
                "genes.not_walkable",
                f"'genes' contains {expected} gene entries but the walker "
                f"extracted 0 -- the report format has moved ahead of the "
                f"parser and every gene would be silently dropped",
            )
        )
    elif blocks < expected:
        issues.append(
            SchemaIssue(
                "error",
                "genes.undercounted",
                f"'genes' contains {expected} gene entries but the walker "
                f"extracted only {blocks} (detected format: {detected})",
            )
        )
    elif blocks > expected:
        issues.append(
            SchemaIssue(
                "warning",
                "genes.overcounted",
                f"the walker extracted {blocks} gene blocks from {expected} "
                f"recognized gene entries (detected format: {detected})",
            )
        )

    if gene_blocks:
        _check_gene_payloads(gene_blocks, issues)

    return detected, expected, blocks


def _check_drugs(report: Mapping[str, Any], issues: List[SchemaIssue]) -> None:
    """Validate ``drugs[source][drug].guidelines[].annotations[]``.

    That chain is the whole of ``PharmCATParser._parse_drugs``; every field it
    reads off an annotation is optional (3.4.0 dropped ``source``, ``citations``
    and ``urls`` from drug entries without breaking anything), so only the
    container *types* are enforced.
    """
    if "drugs" not in report:
        return  # a genes-only payload is legitimate

    drugs = report.get("drugs")
    if drugs is None:
        # ``data.get("drugs", {})`` returns None when the key exists holding
        # null, so _parse_drugs dies on .items(). No real payload has one.
        issues.append(
            SchemaIssue(
                "error",
                "drugs.null",
                "'drugs' is present but null; the parser reads it with "
                "get('drugs', {}), which yields None and fails on .items()",
            )
        )
        return
    if not isinstance(drugs, Mapping):
        issues.append(
            SchemaIssue(
                "error",
                "drugs.not_a_mapping",
                f"'drugs' is {type(drugs).__name__}, expected an object keyed by "
                f"guideline source",
            )
        )
        return

    broken: Dict[str, List[str]] = {}

    def flag(code: str, where: str) -> None:
        broken.setdefault(code, []).append(where)

    for source, drugs_in_source in drugs.items():
        if not isinstance(drugs_in_source, Mapping):
            flag(
                "drugs.source_not_a_mapping",
                f"{source} ({type(drugs_in_source).__name__})",
            )
            continue

        for drug_name, drug_data in drugs_in_source.items():
            if not isinstance(drug_data, Mapping):
                flag("drugs.entry_not_a_mapping", f"{source}/{drug_name}")
                continue

            if "guidelines" not in drug_data:
                flag("drugs.guidelines_missing", f"{source}/{drug_name}")
                continue

            guidelines = drug_data.get("guidelines")
            if guidelines is None:
                flag("drugs.guidelines_null", f"{source}/{drug_name}")
                continue
            if not isinstance(guidelines, list):
                flag(
                    "drugs.guidelines_not_a_list",
                    f"{source}/{drug_name} ({type(guidelines).__name__})",
                )
                continue

            for guideline in guidelines:
                if not isinstance(guideline, Mapping):
                    flag("drugs.guideline_not_a_mapping", f"{source}/{drug_name}")
                    continue
                annotations = guideline.get("annotations")
                if annotations is None:
                    if "annotations" in guideline:
                        flag("drugs.annotations_null", f"{source}/{drug_name}")
                    continue
                if not isinstance(annotations, list):
                    flag(
                        "drugs.annotations_not_a_list",
                        f"{source}/{drug_name} ({type(annotations).__name__})",
                    )

    for code, where in broken.items():
        severity: Severity = (
            "warning" if code == "drugs.guidelines_missing" else "error"
        )
        issues.append(
            SchemaIssue(
                severity,
                code,
                _describe_drug_breakage(code, where),
            )
        )


def _describe_drug_breakage(code: str, where: Sequence[str]) -> str:
    shown = ", ".join(where[:_MAX_REPORTED_DRUG_ISSUES])
    more = len(where) - _MAX_REPORTED_DRUG_ISSUES
    tail = f" (+{more} more)" if more > 0 else ""
    return (
        f"{len(where)} drug entr{'y' if len(where) == 1 else 'ies'} break the "
        f"drugs->source->drug->guidelines[]->annotations[] walk: {shown}{tail}"
    )


def _check_version(
    report: Mapping[str, Any], issues: List[SchemaIssue]
) -> Tuple[Optional[str], Optional[Tuple[int, int]], bool]:
    raw = report.get("pharmcatVersion")

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        issues.append(
            SchemaIssue(
                "warning",
                "version.missing",
                "report.json carries no 'pharmcatVersion'; results cannot be "
                "attributed to a verified PharmCAT release",
            )
        )
        return None, None, False

    if not isinstance(raw, str):
        # Do not stringify a non-string into supportedness -- 3.4 as a JSON
        # number is not the release string "3.4.0" and must not read as one.
        issues.append(
            SchemaIssue(
                "warning",
                "version.unparseable",
                f"'pharmcatVersion' is {type(raw).__name__} ({raw!r}), not a "
                f"version string; results cannot be attributed to a verified "
                f"release",
            )
        )
        return str(raw), None, False

    version = raw.strip()
    parsed = parse_pharmcat_version(version)
    if parsed is None:
        issues.append(
            SchemaIssue(
                "warning",
                "version.unparseable",
                f"'pharmcatVersion' {version!r} is not a recognizable version "
                f"number; results cannot be attributed to a verified release",
            )
        )
        return version, None, False

    series = (parsed[0], parsed[1])
    if series in SUPPORTED_VERSION_SERIES:
        return version, series, True

    known = ", ".join(f"{a}.{b}" for a, b in sorted(SUPPORTED_VERSION_SERIES))
    issues.append(
        SchemaIssue(
            "warning",
            "version.unsupported",
            f"PharmCAT {version} has not been verified against this parser "
            f"(known-good series: {known}); the structure checks passed, so the "
            f"results are usable, but treat them as unverified until a fixture "
            f"for {series[0]}.{series[1]} is added",
        )
    )
    return version, series, False


def validate_report(report: Any) -> ValidationResult:
    """Check a PharmCAT ``report.json`` payload before anything parses it.

    Two independent gates:

    * **version** -- is ``pharmcatVersion`` a release this parser has been shown
      to handle?  A miss is always a *warning*.  Hard-failing would turn an
      upstream point release into a clinical outage, after the expensive VCF
      preprocessing and PharmCAT run already succeeded, over a bump that is
      usually harmless.  The structural gate below is what has teeth.
    * **structure** -- do the containers the walkers traverse still have the
      types they need?  Violations are *errors*: the parser's ``isinstance``
      guards mean a shape change never raises, it just yields nothing, and an
      empty report is indistinguishable from a clean one.
    """
    issues: List[SchemaIssue] = []

    if not isinstance(report, Mapping):
        issues.append(
            SchemaIssue(
                "error",
                "report.not_an_object",
                f"report.json is {type(report).__name__}, expected a JSON object",
            )
        )
        return ValidationResult(
            version=None,
            version_series=None,
            version_supported=False,
            detected_format="empty",
            gene_entry_count=0,
            gene_block_count=0,
            issues=tuple(issues),
        )

    version, series, supported = _check_version(report, issues)
    detected, entries, blocks = _check_genes(report, issues)
    _check_drugs(report, issues)

    if "unannotatedGeneCalls" in report:
        unannotated = report["unannotatedGeneCalls"]
        if unannotated is None:
            issues.append(
                SchemaIssue(
                    "error",
                    "unannotatedGeneCalls.null",
                    "'unannotatedGeneCalls' is present but null; the parser "
                    "reads it with get(..., []) and then iterates the None",
                )
            )
        elif not isinstance(unannotated, list):
            issues.append(
                SchemaIssue(
                    "error",
                    "unannotatedGeneCalls.not_a_list",
                    f"'unannotatedGeneCalls' is {type(unannotated).__name__}, "
                    f"expected a list of gene call objects",
                )
            )

    messages = report.get("messages")
    if messages is not None and not isinstance(messages, list):
        issues.append(
            SchemaIssue(
                "warning",
                "messages.not_a_list",
                f"'messages' is {type(messages).__name__}, expected a list",
            )
        )

    return ValidationResult(
        version=version,
        version_series=series,
        version_supported=supported,
        detected_format=detected,
        gene_entry_count=entries,
        gene_block_count=blocks,
        issues=tuple(issues),
    )


# PharmCAT's code for each guideline source (a drug entry's "source"), as its
# report.json names the section that holds it. The database lane stores the code;
# the JSON lane reads the section name.
GUIDELINE_SOURCE_NAMES = {
    "CPIC_GUIDELINE": "CPIC Guideline Annotation",
    "DPWG_GUIDELINE": "DPWG Guideline Annotation",
    "FDA_LABEL": "FDA Label Annotation",
    "FDA_ASSOC": "FDA PGx Association",
}


def guideline_source_name(value: Any) -> str:
    """The section name for a PharmCAT guideline source code; a name passes through,
    and anything unrecognised stays as given ("" for nothing)."""
    text = str(value or "").strip()
    return GUIDELINE_SOURCE_NAMES.get(text.upper(), text)


# PharmCAT's order of its guideline sources: CPIC, DPWG, FDA label, FDA PGx
# association, as its report.json orders its "drugs" sections and its HTML report
# lists a drug's annotations.
GUIDELINE_SOURCE_ORDER = tuple(GUIDELINE_SOURCE_NAMES.values())


def guideline_source_rank(value: Any) -> int:
    """Where a guideline source (code or section name) comes in PharmCAT's order
    (GUIDELINE_SOURCE_ORDER). A source it does not know comes after them."""
    name = guideline_source_name(value)
    if name in GUIDELINE_SOURCE_ORDER:
        return GUIDELINE_SOURCE_ORDER.index(name)
    return len(GUIDELINE_SOURCE_ORDER)


# PharmCAT's own label for a diplotype of its reference alleles. Its TSV prints the
# alleles' names instead, and CFTR's reference allele is named "ivacaftor
# non-responsive CFTR sequence": the summary's longest cell by far, twice over.
#
# It lives here, beside the other knowledge of what PharmCAT writes, rather than in
# the report generator: the generator imports the database layer, and an offline
# checker that only reads JSON should not need a password to learn this pattern.
PHARMCAT_REFERENCE_LABEL = re.compile(r"Reference(?:/Reference)?")
