"""The upload page's file picker offers every kind of file the server analyzes.

`<input type="file" accept="...">` is a filter, not a hint: the file dialogs of
Windows, macOS and GNOME open showing only matching files, so a type missing from
the list is a type most people cannot pick. 23andMe and AncestryDNA exports have been
analyzed since 0.4.3 (#236), and the list never gained `.txt` or `.csv` -- the lane
existed on the server and was unreachable from the page.

The extensions per type are the ones FileProcessor's detector recognizes; a type is
covered when at least one of its spellings is offered.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.api.routes.upload_router import NEXTFLOW_INPUT_TYPES

PAGE = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"

#: What a user's file of each analyzed type is called, as the detector reads names.
EXTENSIONS = {
    "vcf": (".vcf", ".vcf.gz"),
    "bcf": (".bcf",),
    "gvcf": (".gvcf", ".gvcf.gz", ".g.vcf", ".g.vcf.gz"),
    "bam": (".bam",),
    "cram": (".cram",),
    "sam": (".sam",),
    "fastq": (".fastq", ".fq", ".fastq.gz", ".fq.gz"),
    # Both vendors' raw-data downloads, once unzipped (_detect_consumer_array runs
    # on .txt and .csv only).
    "23andme": (".txt",),
    "ancestry": (".txt",),
    # Every other genotype export, as each vendor hands it out: a table, a zip of
    # one, FamilyTreeDNA's gzipped CSV, a PLINK fileset's .bed/.bim/.fam or .ped/.map.
    "array": (".csv", ".tsv", ".zip", ".csv.gz", ".bed", ".ped"),
}


def _accepted() -> list[str]:
    html = PAGE.read_text(encoding="utf-8")
    found = re.search(r'<input[^>]*id="genomicFile"[^>]*>', html)
    assert found, "the upload form's file input is gone"
    attr = re.search(r'accept="([^"]*)"', found.group(0))
    assert attr, "the file input has no accept list"
    return [e.strip().lower() for e in attr.group(1).split(",") if e.strip()]


def _offered(name: str, accepted: list[str]) -> bool:
    # A browser matches an accept extension against the end of the file name.
    return any(name.endswith(ext) for ext in accepted)


def test_every_type_the_server_analyzes_is_offered_by_the_picker():
    accepted = _accepted()
    unreachable = sorted(
        kind
        for kind in NEXTFLOW_INPUT_TYPES
        if not any(_offered(f"sample{ext}", accepted) for ext in EXTENSIONS[kind])
    )
    assert unreachable == []


def test_the_table_above_covers_every_analyzed_type():
    """A type added to the pipeline without a row here would pass the test above by
    being skipped."""
    assert set(NEXTFLOW_INPUT_TYPES) <= set(EXTENSIONS)


def test_the_consumer_exports_are_offered_under_the_names_they_arrive_as():
    accepted = _accepted()
    for name in (
        "genome_Jane_Doe_v5_Full_20240101.txt",
        "genome_Jane_Doe_v5_Full_20240101.zip",
        "AncestryDNA.txt",
        "MyHeritage_raw_dna_data.csv",
        "37_Jane_Doe_Chr1_22_X.csv.gz",
    ):
        assert _offered(name, accepted), name


def test_every_file_of_a_plink_fileset_can_be_chosen_together():
    """The .bim and .fam (or .map) are read with the .bed (or .ped); a picker that
    hides them makes the fileset impossible to upload whole."""
    accepted = _accepted()
    for suffix in (".bed", ".bim", ".fam", ".ped", ".map"):
        assert _offered(f"cohort{suffix}", accepted), suffix
