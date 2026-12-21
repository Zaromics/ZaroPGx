"""gatk-api /gvcf-to-vcf: a real genotyping, or a loud failure. Never a quiet success.

Why this endpoint exists is pinned in tests/test_input_type_honesty.py: PharmCAT 3.4.0
DETECTS a gVCF and refuses it, and main.nf's PharmCAT curl ends in ``|| true``, so a
gVCF carried downstream produces no PharmCAT output and no error. This module pins the
three things that make the conversion trustworthy:

* **The command is the conversion.** Two ``GenotypeGVCFs`` passes as argv lists -- the
  input path derives from an uploaded filename -- one over PharmCAT's own position list
  with ``--include-non-variant-sites`` and one over its complement, joined with
  ``bcftools concat -a``. The first pass is the whole point of the lane: its rows are
  called reference data, not the ``--absent-to-ref`` fabrication a plain VCF needs.
  ``-L pharmcat_regions.bed`` is measurably the wrong interval list (350x the file for
  identical PharmCAT results, and ~30x the PyPGx runtime per gene) and must not appear.

* **The prerequisite is checked, loudly.** ``pharmcat_positions.vcf`` is staged under
  the ``/reference`` bind mount, not shipped in the image, and a long-lived deployment
  will not have it -- genome-downloader short-circuits on
  ``/reference/.download_complete``. Absent, the endpoint answers 400 NAMING THE PATH,
  rather than genotyping against nothing.

* **The result is vouched for**, including its NAME. PharmCAT condemns a
  ``*.g.vcf[.gz]`` filename before reading a byte, so a correct conversion published
  under the wrong name is still refused at the far end of the run.

The module is imported out-of-container the way tests/test_bcf_to_vcf_endpoint.py does
(stubbed psutil/job_client, temp data and reference trees), and gatk/bcftools are a
recorded fake, because neither exists in the unit-test environment.
"""

import gzip
import hashlib
import importlib.util
import io
import logging
import os
import pathlib
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.utils import reference_layout

REPO_ROOT = Path(__file__).resolve().parent.parent
GATK_API_SOURCE = REPO_ROOT / "docker" / "gatk-api" / "gatk_api.py"

# Not a real gVCF: every tool that would read one is faked below, so the body only has
# to be bytes the endpoint streams to disk and hands to bcftools.
GVCF_BYTES = (
    b"##fileformat=VCFv4.2\n"
    b"##GVCFBlock0-1=minGQ=0(inclusive),maxGQ=1(exclusive)\n"
    b'##ALT=<ID=NON_REF,Description="Represents any possible alternative allele">\n'
    b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tNA12878\n"
)

VCF_HEADER = (
    "##fileformat=VCFv4.2\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tNA12878\n"
)

# The staged position list. Four distinct positions, so "covered N of 4" is a number
# this module controls rather than one it has to know PharmCAT's release by heart for.
PHARMCAT_POSITION_ROWS = [
    ("chr10", 94761900),
    ("chr10", 94781859),
    ("chr22", 42126611),
    ("chr22", 42127941),
]


def _vcf_text(rows, header_extra=()):
    """Rows are (chrom, pos) or (chrom, pos, genotype); the genotype defaults to 0/0.

    A sample column is written because the endpoint's coverage count reads the genotype
    -- ``--include-non-variant-sites`` emits a row at EVERY interval position, including
    ones the gVCF had no block for, and those come back ``./.``. Counting them would
    report full coverage for a file that covered nothing.

    Rows are written as GenotypeGVCFs writes them (measured on a panel gVCF): a 0/0 is
    a reference-block row, `REF ALT=.` with GT:DP:RGQ and a confident RGQ --
    rewrite_homref_to_pharmcat_alleles no-calls a 0/0 row it cannot stand behind -- and
    a position the gVCF had no block for is a bare `GT ./.`.

    `header_extra` lines go before the #CHROM line, as a real header carries them.
    """
    lines = []
    for row in rows:
        chrom, pos = row[0], row[1]
        genotype = row[2] if len(row) > 2 else "0/0"
        if genotype == "0/0":
            lines.append(f"{chrom}\t{pos}\t.\tG\t.\t.\t.\t.\tGT:DP:RGQ\t0/0:30:99\n")
        else:
            lines.append(f"{chrom}\t{pos}\t.\tG\t.\t.\t.\t.\tGT\t{genotype}\n")
    head, chrom_line = VCF_HEADER.rsplit("#CHROM", 1)
    extra = "".join(f"{line}\n" for line in header_extra)
    return head + extra + "#CHROM" + chrom_line + "".join(lines)


def _positions_text(rows):
    """PharmCAT's position list: one SNV record per position."""
    return VCF_HEADER + "".join(
        f"{chrom}\t{pos}\trsX\tG\tA\t.\tPASS\t.\tGT\t0/0\n" for chrom, pos in rows
    )


def _fake_psutil():
    module = types.ModuleType("psutil")
    module.virtual_memory = lambda: types.SimpleNamespace(total=16 * 1024**3)
    module.Process = lambda *a, **k: types.SimpleNamespace()
    return module


def _fake_job_client():
    module = types.ModuleType("job_client")

    class JobClient:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("no job server in tests")

    module.JobClient = JobClient
    module.create_job_client = lambda *a, **k: JobClient()
    return module


@pytest.fixture(scope="module")
def gatk_api(tmp_path_factory):
    """Import the sidecar module out-of-container, pointed at temp data/reference trees.

    The GRCh38 FASTA and PharmCAT's position list are written for real (as ordinary
    files -- nothing reads their contents except count_vcf_positions, which is
    production code and is exercised here), because both are existence-checked before
    any subprocess runs and their absence is its own tested 400.
    """
    root = tmp_path_factory.mktemp("gatk_api_gvcf_home")
    reference = root / "reference"
    hg38 = reference_layout.path("hg38", reference)
    hg38.parent.mkdir(parents=True)
    hg38.write_text(">chr10\nACGT\n")
    positions = reference_layout.path("pharmcat_positions", reference)
    positions.parent.mkdir(parents=True)
    positions.write_text(_positions_text(PHARMCAT_POSITION_ROWS))

    before_handlers = list(logging.root.handlers)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATA_DIR", str(root / "data"))
        mp.setenv("TMPDIR", str(root / "tmp"))
        mp.setenv("REFERENCE_DIR", str(reference))
        mp.setitem(sys.modules, "psutil", _fake_psutil())
        mp.setitem(sys.modules, "job_client", _fake_job_client())

        spec = importlib.util.spec_from_file_location(
            "zaropgx_gatk_api_gvcf_under_test", GATK_API_SOURCE
        )
        module = importlib.util.module_from_spec(spec)
        mp.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        # /gvcf-to-vcf checks the position list against its pin; this stand-in is
        # pinned here.
        module.PHARMCAT_POSITIONS_PIN = hashlib.sha256(
            (reference / "pharmcat" / "pharmcat_positions.vcf").read_bytes()
        ).hexdigest()
        yield module

    for handler in list(logging.root.handlers):
        if handler not in before_handlers:
            logging.root.removeHandler(handler)
    for handler in getattr(module, "_log_handlers", []):
        handler.close()


@pytest.fixture()
def client(gatk_api):
    return TestClient(gatk_api.app)


class _FakeBgzip:
    """What FakeTools.Popen hands back: a writable stdin and an exit code.

    Gzip rather than BGZF, which is the same distinction the rest of this fake makes
    (`bcftools view -O z` writes plain gzip here too): the module only ever reads these
    files back through `gzip.open`, and `_looks_gzipped` checks the magic bytes both
    formats share.
    """

    class _Stdin(io.BytesIO):
        """A stdin that survives being closed, because the caller closes it.

        `normalize_staged_gvcf` closes bgzip's stdin and then waits on it, exactly as a
        real pipe requires. A bare BytesIO drops its buffer on close and `getvalue()`
        then raises, so the bytes are kept here before close takes effect -- the fake
        has to tolerate the real calling convention rather than dictate one.
        """

        def __init__(self):
            super().__init__()
            self.written = b""

        def close(self):
            self.written = self.getvalue()
            super().close()

    def __init__(self, sink, returncode):
        self._sink = sink
        self._returncode = returncode
        self.stdin = self._Stdin()

    def wait(self):
        if self._sink is not None and self._returncode == 0:
            written = self.stdin.written if self.stdin.closed else self.stdin.getvalue()
            self._sink.write(gzip.compress(written))
            self._sink.flush()
        return self._returncode


class FakeTools:
    """Stands in for the module's `subprocess` binding, recording every argv.

    Models just enough of gatk and bcftools for the four-step conversion:

    * `bcftools view -O z -o OUT IN` writes a gzipped VCF (the staging re-encode).
    * `gatk GenotypeGVCFs -V IN ... -O OUT` writes `pgx_rows` when the argv carries
      `--include-non-variant-sites`, and `variant_rows` otherwise.
    * `bcftools view -H -R BED ... -o OUT STAGED` writes the text lines in
      `span_records` for the gVCF's own records at PharmCAT's positions, and those in
      `gene_records` for its records over PyPGx's genes (OUT `pypgx_gene_records.txt`).
    * `bcftools view -T ^ROWS ... -o OUT IN` writes IN's rows minus those at a position
      ROWS lists, and refuses an empty ROWS as bcftools 1.24 does (exit 255, "Failed to
      read the targets"; measured on a chrM-only gVCF cut from the demo reads).
    * `bcftools concat -a ... -o OUT A B` writes the union of what A and B hold,
      header lines included (measured: bcftools 1.24 carries a header line of either
      input into its output).
    * `bcftools index -t X` touches `X.tbi`.
    * `bcftools reheader -h HDR -o OUT IN` writes IN's rows under HDR's lines.
    * The staging re-encode keeps the upload's `##contig` and `##ZaroPGx_` lines, and
      GenotypeGVCFs carries the input's `##ZaroPGx_` lines into each pass's output (both
      measured: bcftools 1.24, GATK 4.7.0.0, on a gVCF with such lines planted).

    EVERY INPUT PATH IS OPENED, and a missing one fails the call the way the real tool
    would (exit 2, stderr naming the file). Without that the fake decided its output
    purely from the subcommand and never looked at what it was pointed at: rewriting
    every `-V` and every positional input to `/nonexistent` left 30 of this module's 31
    tests green, so nothing here pinned that the four steps are actually chained -- that
    GenotypeGVCFs reads the STAGED, indexed copy rather than the raw upload, or that
    concat reads the two files the passes just wrote.

    `failing`, `payload` and the row lists exist so a non-zero exit, a
    not-actually-BGZF output and an empty result can each be provoked.
    """

    SubprocessError = subprocess.SubprocessError
    CalledProcessError = subprocess.CalledProcessError
    TimeoutExpired = subprocess.TimeoutExpired
    PIPE = subprocess.PIPE
    STDOUT = subprocess.STDOUT

    def __init__(self):
        self.calls = []
        self.pgx_rows = list(PHARMCAT_POSITION_ROWS)
        self.variant_rows = [("chr1", 1000), ("chrM", 1555)]
        self.span_records = []
        self.span_beds = []
        self.gene_records = []
        self.gene_beds = []
        self.rows_by_path = {}
        self.headers_by_path = {}
        # (tool, subcommand-or-None) -> exit code, for provoking one failure at a time.
        self.failing = {}
        self.stderr = b""
        # None means "write real gzip"; bytes are written verbatim by concat instead.
        self.payload = None
        self.concat_drops_headers = False
        # Header lines starting with one of these are lost by concat, the others kept.
        self.concat_drops_prefixes = ()
        self.index_writes_tbi = True

    def argvs(self):
        return [list(call) for call in self.calls]

    def ran(self, *prefix):
        want = list(prefix)
        return [argv for argv in self.argvs() if argv[: len(want)] == want]

    def genotype_calls(self):
        return [argv for argv in self.argvs() if argv[:2] == ["gatk", "GenotypeGVCFs"]]

    @staticmethod
    def _flag_value(argv, flag):
        return argv[argv.index(flag) + 1]

    def _write(self, path, rows, header_extra=()):
        self.rows_by_path[path] = list(rows)
        self.headers_by_path[path] = list(header_extra)
        Path(path).write_bytes(
            gzip.compress(_vcf_text(rows, header_extra).encode("utf-8"))
        )

    @staticmethod
    def _inputs(argv):
        """The paths this command READS, so a broken chain cannot go unnoticed."""
        tool, sub = argv[0], (argv[1] if len(argv) > 1 else "")
        if tool == "gatk" and sub == "GenotypeGVCFs":
            return [FakeTools._flag_value(argv, flag) for flag in ("-R", "-V")]
        if tool == "bcftools" and sub == "view":
            side = [
                argv[argv.index(flag) + 1].lstrip("^")
                for flag in ("-R", "-T")
                if flag in argv
            ]
            return side + [argv[-1]]
        if tool == "bcftools" and sub == "concat":
            return argv[argv.index("-o") + 2 :]
        if tool == "bcftools" and sub == "reheader":
            return [FakeTools._flag_value(argv, "-h"), argv[-1]]
        if tool == "bcftools" and sub == "index":
            return [argv[-1]]
        return []

    def Popen(self, argv, **kwargs):
        """`bgzip -c`, the one tool this module drives by pipe rather than by argv.

        normalize_staged_gvcf writes the renamed gVCF into bgzip's stdin so the file
        never exists uncompressed -- an uncompressed whole-genome gVCF is tens of
        gigabytes of scratch. The stand-in gzips whatever is written and hands back
        something with bgzip's own interface: `.stdin`, and a `.wait()` returning the
        exit code. `failing[('bgzip', '-c')]` provokes a non-zero one.
        """
        self.calls.append(argv)
        code = self.failing.get((argv[0], argv[1] if len(argv) > 1 else ""), 0)
        sink = kwargs.get("stdout")
        return _FakeBgzip(sink, code)

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        tool = argv[0]
        sub = argv[1] if len(argv) > 1 else ""

        for path in self._inputs(argv):
            if not os.path.exists(path):
                return subprocess.CompletedProcess(
                    argv,
                    2,
                    b"",
                    f"{tool}: {path}: No such file or directory".encode("utf-8"),
                )

        code = self.failing.get((tool, sub), self.failing.get((tool, None), 0))
        if code:
            return subprocess.CompletedProcess(argv, code, b"", self.stderr)

        if tool == "gatk" and sub == "GenotypeGVCFs":
            out = self._flag_value(argv, "-O")
            rows = (
                self.pgx_rows
                if "--include-non-variant-sites" in argv
                else self.variant_rows
            )
            # Read off the file itself, not this fake's books: the staged copy may have
            # been replaced since it was written (a reheader, then os.replace).
            source = Path(self._flag_value(argv, "-V")).read_bytes()
            if source[:2] == b"\x1f\x8b":
                source = gzip.decompress(source)
            carried = [
                line
                for line in source.decode("utf-8", "replace").splitlines()
                if line.startswith("##ZaroPGx_")
            ]
            self._write(out, rows, carried)
        elif tool == "bcftools" and sub == "view":
            source = argv[-1]
            if "-R" in argv:
                bed = Path(self._flag_value(argv, "-R")).read_text(encoding="utf-8")
                out = self._flag_value(argv, "-o")
                genes = out.endswith("pypgx_gene_records.txt")
                (self.gene_beds if genes else self.span_beds).append(bed)
                Path(out).write_text(
                    "".join(self.gene_records if genes else self.span_records),
                    encoding="utf-8",
                )
            elif "-T" in argv:
                targets = self._flag_value(argv, "-T")
                listed = Path(targets.lstrip("^")).read_text(encoding="utf-8")
                if not listed.strip():
                    # As bcftools 1.24 words it, the argument with its "^".
                    return subprocess.CompletedProcess(
                        argv,
                        255,
                        b"",
                        f"Failed to read the targets: {targets}\n".encode("utf-8"),
                    )
                drop = {tuple(line.split("\t")) for line in listed.splitlines()}
                self._write(
                    self._flag_value(argv, "-o"),
                    [
                        row
                        for row in self.rows_by_path.get(source, [])
                        if (row[0], str(row[1])) not in drop
                    ],
                )
            elif source.endswith((".pharmcat_alleles.vcf", ".general.vcf")):
                # The PharmCAT-alleles rewrite of the PGx pass: carry its rows, so the
                # coverage count downstream reads what the rewrite actually wrote.
                rows, extra = [], []
                for line in Path(source).read_text(encoding="utf-8").splitlines():
                    if line.startswith("##ZaroPGx"):
                        extra.append(line)
                    elif line and not line.startswith("#"):
                        f = line.split("\t")
                        rows.append((f[0], int(f[1]), f[9].split(":")[0]))
                self._write(self._flag_value(argv, "-o"), rows, extra)
            else:
                # The staging re-encode: the upload's ##contig lines come along, as
                # they do through `bcftools view`.
                raw = Path(source).read_bytes()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                contigs = [
                    line
                    for line in raw.decode("utf-8", "replace").splitlines()
                    if line.startswith(("##contig=", "##ZaroPGx_"))
                ]
                self._write(self._flag_value(argv, "-o"), [("chr1", 1)], contigs)
        elif tool == "bcftools" and sub == "concat":
            out = self._flag_value(argv, "-o")
            if self.payload is not None:
                Path(out).write_bytes(self.payload)
                self.rows_by_path[out] = []
            else:
                merged, extra = [], []
                for source in argv[argv.index("-o") + 2 :]:
                    merged.extend(self.rows_by_path.get(source, []))
                    extra.extend(self.headers_by_path.get(source, []))
                kept = [
                    line
                    for line in extra
                    if not line.startswith(self.concat_drops_prefixes or ("\0",))
                ]
                self._write(out, merged, [] if self.concat_drops_headers else kept)
        elif tool == "bcftools" and sub == "reheader":
            header = Path(self._flag_value(argv, "-h")).read_bytes().decode("latin-1")
            self._write(
                self._flag_value(argv, "-o"),
                self.rows_by_path.get(argv[-1], []),
                [
                    line
                    for line in header.splitlines()
                    if line.startswith(("##contig=", "##ZaroPGx_"))
                ],
            )
        elif tool == "bcftools" and sub == "index" and self.index_writes_tbi:
            Path(f"{argv[-1]}.tbi").write_bytes(b"TBI\x01")

        return subprocess.CompletedProcess(argv, 0, b"", self.stderr)


@pytest.fixture()
def tools(gatk_api, monkeypatch):
    fake = FakeTools()
    monkeypatch.setattr(gatk_api, "subprocess", fake)
    return fake


def _post(client, filename="sample.g.vcf.gz", body=GVCF_BYTES, **extra):
    return client.post(
        "/gvcf-to-vcf",
        files={"file": (filename, body, "application/octet-stream")},
        data={"reference_genome": "hg38", **extra},
    )


# ---------------------------------------------------------------------------
# The conversion itself: two passes, exact complements, joined
# ---------------------------------------------------------------------------
def test_the_pgx_pass_emits_reference_calls_over_pharmcats_positions(
    client, tools, gatk_api
):
    """The reason the lane exists at all.

    Without --include-non-variant-sites the output is variant rows only and every PGx
    reference position is a no-call -- measured at ONE record on the probe gVCF, versus
    1,362 with it. That is the difference between called reference data and PharmCAT's
    --absent-to-ref fabrication.
    """
    resp = _post(client)

    assert resp.status_code == 200, resp.text
    passes = tools.genotype_calls()
    assert len(passes) == 2, tools.argvs()

    pgx = [argv for argv in passes if "--include-non-variant-sites" in argv]
    assert len(pgx) == 1, "exactly one pass may emit non-variant sites"
    assert pgx[0][pgx[0].index("-L") + 1] == gatk_api.PHARMCAT_POSITIONS_PATH
    assert "-XL" not in pgx[0], "the reference pass is bounded by -L, never by -XL"


def test_the_variant_pass_covers_everything_the_pgx_pass_excluded(
    client, tools, gatk_api
):
    """-XL of the same file, so the two passes are exact complements.

    That is what makes `bcftools concat -a` of the pair duplicate-free by construction,
    and it is what keeps PyPGx and the mtDNA sidecar supplied: PharmCAT's position list
    carries no chrM at all, so every chrM variant lands in this pass.
    """
    _post(client)

    variant = [
        argv
        for argv in tools.genotype_calls()
        if "--include-non-variant-sites" not in argv
    ]
    assert len(variant) == 1, tools.argvs()
    assert variant[0][variant[0].index("-XL") + 1] == gatk_api.PHARMCAT_POSITIONS_PATH
    assert "-L" not in variant[0]


def test_only_the_pgx_pass_runs_at_calling_threshold_zero(client, tools):
    """At GATK's default of 30, a variant that fails the threshold is not no-called: it
    is written as a reference-block row, 0/0 with the het's GQ as RGQ. Measured on a
    panel gVCF: CYP4F2 rs4020346 (0/1, 5 of 34 reads alt, QUAL 15.6) came out
    `T . 0.12 GT:DP:RGQ 0/0:34:23`, which no rule applied afterwards can tell from
    covered reference. At 0 the row keeps the caller's genotype, AD and QUAL, and
    rewrite_homref_to_pharmcat_alleles makes it a no-call. The variant pass is the
    ordinary calling step and keeps GATK's default."""
    resp = _post(client)

    # The status assertion is not decoration: a bare `for argv in ...: assert` over an
    # EMPTY list passes. Pointing PHARMCAT_POSITIONS_PATH at the regions BED 400s this
    # endpoint before a single tool runs, and this test and three of its neighbours
    # went on passing over nothing.
    assert resp.status_code == 200, resp.text
    assert len(tools.genotype_calls()) == 2, tools.argvs()

    flag = "--standard-min-confidence-threshold-for-calling"
    for argv in tools.genotype_calls():
        assert "-stand-call-conf" not in argv, argv
        if "--include-non-variant-sites" in argv:
            assert argv[argv.index(flag) + 1] == "0", argv
        else:
            assert flag not in argv, argv


def test_the_regions_bed_is_not_the_interval_list(client, tools):
    """Measured: identical PharmCAT results (21/21 genes both ways), 350x the file
    (4.8 MB vs 13 KB) and ~30x the PyPGx runtime per gene (2m29s vs 5.1s) -- which over
    ZaroPGx's ~20 genes is roughly 45 minutes of nothing. The BED is not a more
    thorough alternative; it is the same answer, slower."""
    resp = _post(client)

    assert resp.status_code == 200, resp.text
    assert tools.argvs(), "nothing ran, so this loop would assert over nothing"

    for argv in tools.argvs():
        assert not any("pharmcat_regions" in str(token) for token in argv), argv


def test_the_two_passes_are_merged_into_one_file(client, tools):
    concat = tools.ran("bcftools", "concat")
    assert concat == [], "nothing should have run yet"

    resp = _post(client)

    assert resp.status_code == 200, resp.text
    concat = tools.ran("bcftools", "concat")
    assert len(concat) == 1, tools.argvs()
    assert "-a" in concat[0], "-a is what allows the two passes' interleaved positions"
    assert "-D" in concat[0], (
        "-D is load-bearing, not tidiness: GATK selects records for a VariantWalker by "
        "OVERLAP, so a record starting outside a PharmCAT interval and extending into "
        "it satisfies both -L and -XL and is emitted by both passes. `concat -a` alone "
        "keeps both copies and the duplicate reaches PyPGx and PharmCAT."
    )
    # And it merges THE TWO PASSES, not two paths that happen to be named plausibly --
    # the PGx pass by way of its PharmCAT-alleles rewrite (see
    # rewrite_homref_to_pharmcat_alleles), which is written from that pass's output.
    # The variant pass by way of the copy that lost the PGx pass's positions (step 3b).
    merged = concat[0][concat[0].index("-o") + 2 :]
    outputs = [argv[argv.index("-O") + 1] for argv in tools.genotype_calls()]
    pgx_pass = next(o for o in outputs if o.endswith("pgx_positions.vcf.gz"))
    variant_pass = next(o for o in outputs if o != pgx_pass)
    trimmed = [argv for argv in tools.ran("bcftools", "view") if "-T" in argv]
    assert len(trimmed) == 1 and trimmed[0][-1] == variant_pass, tools.argvs()
    assert sorted(merged) == sorted(
        [
            trimmed[0][trimmed[0].index("-o") + 1],
            pgx_pass.replace(".vcf.gz", ".general.vcf.gz"),
        ]
    ), merged


def test_every_concat_input_is_indexed_first(client, tools):
    """`concat -a` opens its inputs through their indexes: an unindexed one fails the
    conversion outright (measured: "could not load index" on every gVCF, when the
    trimmed variant pass was first added without one). GATK indexes what it writes;
    anything bcftools writes has to be indexed before the concat."""
    resp = _post(client)
    assert resp.status_code == 200, resp.text

    order = tools.argvs()
    concat = tools.ran("bcftools", "concat")[0]
    gatk_outputs = {argv[argv.index("-O") + 1] for argv in tools.genotype_calls()}
    for source in concat[concat.index("-o") + 2 :]:
        if source in gatk_outputs:
            continue
        indexed = [
            i
            for i, argv in enumerate(order)
            if argv[:2] == ["bcftools", "index"] and argv[-1] == source
        ]
        assert indexed and indexed[0] < order.index(concat), source


def test_the_upload_is_staged_and_indexed_before_genotyping(client, tools):
    """GenotypeGVCFs needs an index and a filename extension it recognises, and the
    stored upload name is guaranteed to be neither: safe_upload_name() has no `.gvcf`
    in SAFE_UPLOAD_EXTENSIONS, so `sample.gvcf` reaches disk with no extension at all.
    The unconditional `bcftools view -Oz` is also what lets a gVCF written as a BCF use
    this lane rather than needing one of its own."""
    resp = _post(client, filename="sample.gvcf")

    assert resp.status_code == 200, resp.text
    # The other `bcftools view`s re-encode the two judged copies of the PGx pass,
    # read the staged gVCF's records at PharmCAT's positions (-R) and trim the variant
    # pass (-T).
    staged = [
        argv
        for argv in tools.ran("bcftools", "view")
        if not argv[-1].endswith((".pharmcat_alleles.vcf", ".general.vcf"))
        and "-R" not in argv
        and "-T" not in argv
    ]
    assert len(staged) == 1, tools.argvs()
    output = staged[0][staged[0].index("-o") + 1]
    assert output.endswith(".vcf.gz"), output

    indexed = [argv[-1] for argv in tools.ran("bcftools", "index", "-t", "-f")]
    assert output in indexed, indexed

    # And GATK is handed THAT file, not the raw upload. This was the unpinned half:
    # every assertion here was about the staging command, none about what the passes
    # were then pointed at, so handing GenotypeGVCFs the unindexed, extension-less
    # upload would have passed.
    upload = staged[0][-1]
    assert upload != output
    for argv in tools.genotype_calls():
        assert argv[argv.index("-V") + 1] == output, argv

    # Order matters: the index has to exist before GATK reads the file.
    order = tools.argvs()
    assert order.index(staged[0]) < order.index(tools.genotype_calls()[0])


def test_every_call_is_an_argv_list(client, tools):
    """The input path derives from an uploaded filename; no shell may re-parse it."""
    resp = _post(client, filename="x;touch pwned;.g.vcf.gz")

    assert resp.status_code == 200, resp.text
    assert tools.argvs(), "nothing ran, so this loop would assert over nothing"

    for argv in tools.argvs():
        assert isinstance(argv, list), argv


# ---------------------------------------------------------------------------
# The output, and what its name promises
# ---------------------------------------------------------------------------
def test_the_output_is_never_named_like_a_gvcf(client, tools):
    """PharmCAT condemns `*.g.vcf[.gz]` by filename before reading a byte
    (pcat/utilities.py:is_gvcf_file), and main.nf's PharmCAT curl swallows the refusal,
    so a correct conversion under the wrong name ends the run with no output and no
    error."""
    resp = _post(client, filename="sample.g.vcf.gz")

    assert resp.status_code == 200, resp.text
    name = Path(resp.json()["vcf_path"]).name
    assert not re.search(r"\.(g|genomic)\.vcf(\.b?gz)?$", name, re.IGNORECASE), name
    assert name.endswith(".genotyped.vcf.gz"), name


def test_the_upload_name_is_sanitised_and_the_output_stem_derived_from_it(
    client, tools
):
    resp = _post(client, filename="../../evil name;.g.vcf.gz")

    assert resp.status_code == 200, resp.text
    stored = Path(tools.ran("bcftools", "view")[0][-1]).name
    assert stored.startswith("evilnameg_"), stored
    assert Path(resp.json()["vcf_path"]).name.startswith("evilnameg_")


def test_the_output_lands_on_the_shared_volume(client, tools, gatk_api):
    """The caller is a Nextflow process in another container; /tmp is invisible to it."""
    resp = _post(client, job_id="job-1")

    vcf_path = resp.json()["vcf_path"]
    assert vcf_path.startswith(os.path.join(gatk_api.DATA_DIR, "results")), vcf_path
    assert not vcf_path.startswith(gatk_api.TEMP_DIR), vcf_path


def test_the_result_is_tabix_indexed(client, tools):
    resp = _post(client)

    assert resp.json()["vcf_index"].endswith(".genotyped.vcf.gz.tbi")


def test_a_failed_index_is_a_warning_not_a_lost_run(client, tools):
    """The pipeline re-indexes when no .tbi travels with the VCF, so this is survivable.

    Only the FINAL index is best effort. The staging index is not: GenotypeGVCFs cannot
    read an unindexed gVCF, so that failure is fatal and is tested separately.
    """
    tools.index_writes_tbi = False

    resp = _post(client)

    assert resp.status_code == 200, resp.text
    assert resp.json()["vcf_index"] is None


def test_the_input_copy_is_not_left_on_the_container(client, tools, gatk_api):
    """A whole-genome gVCF arrives here, and it is re-encoded into a second copy."""
    resp = _post(client)

    # A run that never got as far as writing anything would leave nothing behind
    # either, and this assertion would be about that instead.
    assert resp.status_code == 200, resp.text

    leftovers = list(Path(gatk_api.TEMP_DIR).glob("**/*.vcf.gz"))
    assert leftovers == [], leftovers


def test_the_response_says_how_much_of_pharmcats_list_was_covered(client, tools):
    """A gVCF that omits a region has no reference block there, so those positions are
    absent, not reference. The report reads these counts off the step row."""
    tools.pgx_rows = PHARMCAT_POSITION_ROWS[:3]

    body = _post(client).json()

    assert body["n_pharmcat_positions"] == len(PHARMCAT_POSITION_ROWS)
    assert body["n_pgx_positions_called"] == 3
    assert body["n_positions_absent"] == 1
    assert body["target_build"] == "GRCh38"


def test_the_count_is_an_intersection_not_a_row_count(client, tools):
    """ "Covered 6 of 4 positions" is not a sentence the report may ever print.

    The all-sites pass emits MORE positions than PharmCAT's list contains, and not by a
    little: GATK derives an interval from a VCF record as `start..start+len(REF)-1`, so
    each multi-base-REF record in pharmcat_positions.vcf becomes a run of per-base rows
    at positions that are not themselves in the list. That is why the measured run
    produced 1,362 rows from a 1,226-record list.

    The earlier version of this test fed DUPLICATE rows at positions already in the
    list, which is the one case GenotypeGVCFs cannot produce -- it emits one row per
    site -- so it passed against the row count it was named for.
    """
    padding = [("chr10", 94781860), ("chr10", 94781861)]
    tools.pgx_rows = PHARMCAT_POSITION_ROWS + padding

    body = _post(client).json()

    assert body["n_pharmcat_positions"] == len(PHARMCAT_POSITION_ROWS)
    assert body["n_pgx_positions_called"] == len(PHARMCAT_POSITION_ROWS)
    assert body["n_positions_absent"] == 0


def test_the_inflated_rows_cannot_hide_real_missing_coverage(client, tools):
    """The failure a clamped row count conceals, isolated.

    A file that covers only half of PharmCAT's positions can still emit more rows than
    the list has entries, so `max(0, total - rows)` reports "0 not covered" for a file
    that missed half of them. The intersection reports the two it missed.
    """
    padding = [("chr10", 94781860), ("chr10", 94781861), ("chr10", 94781862)]
    tools.pgx_rows = PHARMCAT_POSITION_ROWS[:2] + padding

    body = _post(client).json()

    assert body["n_pgx_positions_called"] == 2
    assert body["n_positions_absent"] == 2


def test_the_step_row_carries_the_same_counts_the_response_does(
    client, tools, gatk_api, monkeypatch
):
    """The JobStep's output_data is the report's ONLY source for these numbers.

    ``app/utils/gvcf_provenance.py`` reads n_pharmcat_positions / n_pgx_positions_called
    / n_positions_absent off the step row -- never off this response, which no one
    stores. The endpoint built a second literal dict for ``complete_step`` and nothing
    executed it: the module-level ``job_client`` stub raises on construction, so every
    test in this file ran with ``job_client = None`` and skipped the branch entirely.
    Renaming a key there would have deleted the coverage sentence from every gVCF report
    with the suite green. This drives the branch for real.
    """
    completed = {}

    class RecordingJobClient:
        def __init__(self, *args, **kwargs):
            pass

        async def start_step(self, *args, **kwargs):
            return None

        async def log_progress(self, *args, **kwargs):
            return None

        async def complete_step(self, message, output_data=None):
            completed["message"] = message
            completed["output_data"] = output_data

    monkeypatch.setattr(gatk_api, "JobClient", RecordingJobClient)
    tools.pgx_rows = PHARMCAT_POSITION_ROWS[:3]

    body = _post(client, job_id="job-42").json()

    assert completed, "complete_step was never called; the branch is still unexercised"
    output_data = completed["output_data"]
    for key in (
        "n_pharmcat_positions",
        "n_pgx_positions_called",
        "n_positions_absent",
        "target_build",
    ):
        assert output_data[key] == body[key], key
    assert output_data["n_pgx_positions_called"] == 3
    assert output_data["n_positions_absent"] == 1


def test_a_no_call_row_is_not_counted_as_coverage(client, tools):
    """--include-non-variant-sites emits a row at EVERY interval position, including
    ones the gVCF had no reference block for; those come back `./.`. Counting them
    would claim full coverage for a file that covered nothing -- the same fabrication
    PharmCAT's --absent-to-ref makes, arriving through the lane built to avoid it.

    A hom-ref `0/0` row IS coverage; that is the whole point of the pass.
    """
    tools.pgx_rows = [
        (chrom, pos, "0/0" if index < 2 else "./.")
        for index, (chrom, pos) in enumerate(PHARMCAT_POSITION_ROWS)
    ]

    body = _post(client).json()

    assert body["n_pgx_positions_called"] == 2
    assert body["n_positions_absent"] == 2


# ---------------------------------------------------------------------------
# The prerequisite: PharmCAT's position list
# ---------------------------------------------------------------------------
def test_a_missing_position_list_is_a_400_that_names_the_path(
    client, tools, gatk_api, monkeypatch, tmp_path
):
    """It is staged under the /reference bind mount, not shipped in the image, and a
    long-lived deployment will not have it: genome-downloader short-circuits on
    /reference/.download_complete. Verified absent on the maintainer's own machine.
    Without it there is nothing to emit reference calls over, so the run must stop here
    rather than genotype against nothing."""
    missing = str(tmp_path / "pharmcat" / "pharmcat_positions.vcf")
    monkeypatch.setattr(gatk_api, "PHARMCAT_POSITIONS_PATH", missing)

    resp = _post(client)

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert missing in detail, "the operator must be told which path to stage"
    assert "pgx_pharmcat" in detail, "and where a correct copy already exists"
    assert "re-staged on every PharmCAT" in detail
    assert tools.argvs() == [], "nothing may run before the prerequisite is checked"


def test_a_position_list_that_is_present_but_unusable_is_a_400(
    client, tools, gatk_api, monkeypatch, tmp_path
):
    """Present is not usable, and the difference is reachable rather than theoretical.

    genome-downloader's download_file() writes whatever the server returns; its URL is
    templated on PHARMCAT_VERSION, so a bump to a release whose asset is named
    differently 404s and the error body lands at exactly this path -- and because
    gz_path == fasta_path for that entry, nothing extracts or indexes and the status is
    reported "ready". Without a content check GATK gets an unparseable interval list and
    the operator never sees the 400 that names the file and the fix.
    """
    empty = tmp_path / "pharmcat_positions.vcf"
    empty.write_text("404: Not Found\n")
    monkeypatch.setattr(gatk_api, "PHARMCAT_POSITIONS_PATH", str(empty))

    resp = _post(client)

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "no variant records" in detail
    assert "pgx_pharmcat" in detail, "the operator needs somewhere to get a good copy"
    assert tools.argvs() == [], "nothing may run against an unusable interval list"


def test_a_position_list_that_fails_its_pin_is_a_400(
    client, tools, gatk_api, monkeypatch, tmp_path
):
    """A usable list that is not PharmCAT's (tampered, or another release's) is
    refused before anything runs."""
    other = tmp_path / "pharmcat_positions.vcf"
    other.write_text(_positions_text(PHARMCAT_POSITION_ROWS[:1]))
    monkeypatch.setattr(gatk_api, "PHARMCAT_POSITIONS_PATH", str(other))

    resp = _post(client)

    assert resp.status_code == 400, resp.text
    assert "does not match its pinned SHA-256" in resp.json()["detail"]
    assert tools.argvs() == [], "nothing may run against an unverified interval list"


def test_the_position_list_pin_is_genome_downloaders(gatk_api):
    from app.utils.liftover_chain import PHARMCAT_POSITIONS_SHA256

    # One pin table, the manifest's, which genome-downloader reads too.
    assert PHARMCAT_POSITIONS_SHA256 == reference_layout.pins_by_pharmcat(
        "pharmcat_positions"
    )
    downloader = (
        REPO_ROOT / "docker" / "genome-downloader" / "downloader_api.py"
    ).read_text(encoding="utf-8")
    assert 'reference_layout.pins_by_pharmcat("pharmcat_positions")' in downloader
    compose = (REPO_ROOT / "compose.yml").read_text(encoding="utf-8")
    gatk = compose[compose.index("\n  gatk-api:") : compose.index("\n  pypgx:")]
    pinned = re.search(r"PHARMCAT_VERSION=([0-9.]+)", gatk)
    assert pinned, "compose.yml no longer gives gatk-api a PharmCAT version"
    # The release gatk-api runs must be one whose position list it can check.
    assert pinned.group(1) in PHARMCAT_POSITIONS_SHA256
    # And its own default, for a run outside compose, is the same release: the 3.5.1
    # bump left it at 3.4.0.
    source = (REPO_ROOT / "docker" / "gatk-api" / "gatk_api.py").read_text("utf-8")
    assert f'os.environ.get("PHARMCAT_VERSION", "{pinned.group(1)}")' in source


def test_a_missing_reference_fasta_is_a_400(client, tools, gatk_api, monkeypatch):
    monkeypatch.setitem(
        gatk_api.REFERENCE_PATHS, "hg38", "/reference/GRCh38/ucsc/absent.fasta"
    )

    resp = _post(client)

    assert resp.status_code == 400, resp.text
    assert "reference FASTA" in resp.json()["detail"]
    assert tools.argvs() == []


def test_a_missing_grch38_fasta_is_named_as_grch38(
    client, tools, gatk_api, monkeypatch
):
    monkeypatch.setitem(
        gatk_api.REFERENCE_PATHS, "hg38", "/reference/GRCh38/ucsc/absent.fasta"
    )

    detail = _post(client).json()["detail"]

    assert "GRCh38 reference FASTA" in detail
    assert "/reference/GRCh38/ucsc/absent.fasta" in detail


def test_a_missing_grch37_fasta_is_named_as_grch37(
    client, tools, gatk_api, monkeypatch
):
    """A GRCh37 gVCF is genotyped against the GRCh37 FASTA, so that is the one a
    missing-file 400 has to name; it said GRCh38 beside the GRCh37 path."""
    monkeypatch.setitem(
        gatk_api.REFERENCE_PATHS, "hg19", "/reference/GRCh37/ucsc/absent.fasta"
    )

    resp = _post(client, source_build="GRCh37")

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "GRCh37 reference FASTA" in detail
    assert "GRCh38" not in detail
    assert "/reference/GRCh37/ucsc/absent.fasta" in detail
    assert tools.argvs() == []


@pytest.mark.parametrize("reference_genome", ["hg19", "grch37", "chm13"])
def test_only_grch38_is_accepted(client, tools, reference_genome):
    """reference_genome is the build the result is reported on, and that is GRCh38
    only: PharmCAT's position list exists in GRCh38 coordinates. A GRCh37 gVCF says
    so in source_build, not here."""
    resp = _post(client, reference_genome=reference_genome)

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "GRCh38" in detail
    assert "position list" in detail
    assert tools.argvs() == []


def test_grch38_is_accepted_by_either_spelling(client, tools):
    assert _post(client, reference_genome="grch38").status_code == 200
    assert _post(client, reference_genome="hg38").status_code == 200


# ---------------------------------------------------------------------------
# Vouching: never a quiet success
# ---------------------------------------------------------------------------
def test_an_empty_conversion_is_a_loud_error(client, tools):
    """A header-only VCF reads downstream as "no variants found". It is not that."""
    tools.pgx_rows = []
    tools.variant_rows = []

    resp = _post(client)

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"].lower()
    assert "empty" in detail
    assert "no variants found" in detail


def test_a_gvcf_with_no_record_at_pharmcats_positions_is_converted(client, tools):
    """A gVCF over chrM alone (cut from the demo reads): the PGx pass writes no row, so
    there is nothing for the variant pass to give up. bcftools refuses an empty targets
    file, and the conversion answered 500. Now the variant pass is kept whole, and the
    counts the report reads say that none of PharmCAT's positions carried a call."""
    tools.pgx_rows = []
    tools.variant_rows = [("chrM", 263, "1/1"), ("chrM", 750, "1/1")]

    resp = _post(client)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["n_pgx_positions_called"] == 0
    assert body["n_positions_absent"] == body["n_pharmcat_positions"] > 0
    assert not [argv for argv in tools.ran("bcftools", "view") if "-T" in argv]
    concat = tools.ran("bcftools", "concat")[0]
    merged = tools.rows_by_path[concat[concat.index("-o") + 1]]
    assert [row[:2] for row in merged] == [("chrM", 263), ("chrM", 750)]


def test_a_gvcf_with_records_at_pharmcats_positions_still_drops_them_once(
    client, tools
):
    """The other side: rows at PharmCAT's positions, the variant pass loses them."""
    tools.variant_rows = [PHARMCAT_POSITION_ROWS[0], ("chrM", 750)]

    resp = _post(client)

    assert resp.status_code == 200, resp.text
    (dropped,) = [argv for argv in tools.ran("bcftools", "view") if "-T" in argv]
    assert tools.rows_by_path[dropped[dropped.index("-o") + 1]] == [("chrM", 750)]


def test_a_discarded_output_does_not_survive_the_refusal(client, tools):
    """A refused conversion must leave nothing a later step could pick up by path.

    Asked of the exact path the concat was told to write, not of a glob over the data
    tree: the module-scoped sidecar shares one DATA_DIR across this file's tests.
    """
    tools.pgx_rows = []
    tools.variant_rows = []

    _post(client)

    written = tools.ran("bcftools", "concat")[0]
    output = Path(written[written.index("-o") + 1])
    assert not output.exists(), output


def test_an_uncompressed_output_is_refused(client, tools):
    """Everything downstream opens this file as bgzip; plain text is not a conversion.

    Named for what it pins. As `test_a_non_bgzf_output_is_refused` it claimed more than
    the code checks: `_looks_gzipped` reads the two gzip magic bytes and nothing else,
    so a plain-gzip (non-BGZF) VCF would pass. Both callers hand it a `bcftools -O z`
    output, which is genuinely BGZF, so what is actually guarded against -- and what is
    pinned here -- is plain text or an error document where the VCF belongs.
    """
    tools.payload = b"##fileformat=VCFv4.2\nnot compressed at all\n"

    resp = _post(client)

    assert resp.status_code == 500, resp.text
    assert "not compressed at all" in resp.json()["detail"].lower()


def test_an_empty_output_file_is_refused(client, tools):
    tools.payload = b""

    resp = _post(client)

    assert resp.status_code == 500, resp.text
    assert "wrote no VCF" in resp.json()["detail"]


def test_a_failed_genotyping_pass_is_refused_with_the_tools_own_complaint(
    client, tools
):
    """GATK's own sentence has to get out, whatever provoked it.

    This failure used to be the `<*>` flavour's: that file is now renamed before either
    pass runs (normalize_staged_gvcf), and a record carrying no symbolic allele at all
    is refused there rather than here. What is left is every other way a pass can fail
    -- and the operator still needs GATK's words to tell which.
    """
    tools.failing[("gatk", "GenotypeGVCFs")] = 3
    tools.stderr = (
        b"A USER ERROR has occurred: The list of input alleles must contain "
        b"<NON_REF> as an allele"
    )

    resp = _post(client)

    assert resp.status_code == 500, resp.text
    detail = resp.json()["detail"]
    assert "exit code 3" in detail
    assert "must contain <NON_REF>" in detail, "the tool's own complaint must get out"


def test_a_failed_staging_index_is_fatal_not_ignored(client, tools):
    """Unlike the final index, this one is load-bearing: GenotypeGVCFs cannot read an
    unindexed gVCF, so continuing past it would fail later and further away."""
    tools.failing[("bcftools", "index")] = 1

    resp = _post(client)

    assert resp.status_code == 500, resp.text
    assert "Indexing the uploaded gVCF" in resp.json()["detail"]
    assert (
        tools.genotype_calls() == []
    ), "nothing may be genotyped from an unindexed file"


def test_a_failed_concat_is_refused(client, tools):
    tools.failing[("bcftools", "concat")] = 2

    resp = _post(client)

    assert resp.status_code == 500, resp.text
    assert "Merging the two genotyped passes" in resp.json()["detail"]


# --------------------------------------------------------------------------
# PharmCAT's alleles at reference positions (rewrite_homref_to_pharmcat_alleles)
# --------------------------------------------------------------------------

_POSITIONS_HEADER = (
    "##fileformat=VCFv4.2\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tPharmCAT\n"
)
_INDEL = ("chr13", 48037782, "rs746071566", "AGGAGTC", "A,AGGAGTCGGAGTC")
_SNV = ("chr19", 15878920, "rs4020346", "T", "C")


def _positions(tmp_path, rows):
    path = tmp_path / "pharmcat_positions.vcf"
    path.write_text(
        _POSITIONS_HEADER
        + "".join(
            f"{c}\t{p}\t{i}\t{r}\t{a}\t.\tPASS\tPX=G\tGT\t0/0\n"
            for c, p, i, r, a in rows
        ),
        encoding="utf-8",
    )
    return str(path)


def _called(rows):
    """Rows are (chrom, pos, ref, alt, FORMAT, sample) or, with QUAL, (..., qual)."""
    return [
        "##fileformat=VCFv4.2\n",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n",
    ] + [
        f"{c}\t{p}\t.\t{r}\t{a}\t{rest[0] if rest else '.'}\t.\t.\t{fmt}\t{s}\n"
        for c, p, r, a, fmt, s, *rest in rows
    ]


def _indel_rows(at_anchor, sample="0/0:21:60", fmt="GT:DP:RGQ"):
    """GenotypeGVCFs emits one row per base of a multi-base interval: the anchor row
    given, then reference-block rows for the other six bases of _INDEL's REF."""
    return [at_anchor] + [
        ("chr13", 48037782 + offset, "G", ".", fmt, sample) for offset in range(1, 7)
    ]


def _body(lines):
    return [line for line in lines if not line.startswith("#")]


def _genotype(line):
    return line.rstrip("\n").split("\t")[9].split(":", 1)[0]


def test_a_confident_reference_indel_position_gets_pharmcats_alleles(
    gatk_api, tmp_path
):
    """GenotypeGVCFs writes it REF=anchor ALT=., which PharmCAT discards; measured on a
    panel gVCF, that made NUDT15 *3/*6/*9, UGT1A1 *28/*36/*37 and DPYD *3/*7
    uncallable though the positions were covered and reference."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(_indel_rows(("chr13", 48037782, "A", ".", "GT:DP:RGQ", "0/0:21:60"))),
        _positions(tmp_path, [_INDEL]),
    )
    assert (rewritten, demoted) == (1, 0)
    assert _body(lines)[0] == (
        "chr13\t48037782\trs746071566\tAGGAGTC\tA,AGGAGTCGGAGTC\t.\t.\t.\tGT:DP\t0/0:21\n"
    )


@pytest.mark.parametrize(
    "fmt, sample, why",
    [
        ("GT:DP:RGQ", "0/0:21:12", "reference confidence below 20"),
        ("GT:DP:RGQ", "0/0:6:60", "fewer than 7 reads"),
        ("GT:DP", "0/0:21", "no confidence evidence at all"),
    ],
)
def test_a_reference_row_it_cannot_stand_behind_becomes_a_no_call(
    gatk_api, tmp_path, fmt, sample, why
):
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(_indel_rows(("chr13", 48037782, "A", ".", fmt, sample))),
        _positions(tmp_path, [_INDEL]),
    )
    assert (rewritten, demoted) == (0, 1), why
    assert _genotype(_body(lines)[0]) == "./.", why


@pytest.mark.parametrize(
    "row, why",
    [
        # CYP4F2 rs4020346 exactly as GenotypeGVCFs writes it at threshold 0, from the
        # panel gVCF's `0/1:29,5,0:34:23` (the WGS shows the site uncertain).
        (
            (
                "chr19",
                15878920,
                "T",
                "C",
                "GT:AD:DP:GQ:PL",
                "0/1:29,5:34:23:23,0,887",
                "15.63",
            ),
            "a het below QUAL 30",
        ),
        (
            (
                "chr19",
                15878920,
                "T",
                "C",
                "GT:AD:DP:GQ:PL",
                "1/1:0,3:3:9:99,9,0",
                "95.0",
            ),
            "a hom-alt below GQ 20",
        ),
        # The same gVCF's chr19:15878886, a 0/0 on a variant record: 2 of 31 reads alt.
        (
            ("chr19", 15878920, "T", "C", "GT:AD:DP:RGQ", "0/0:29,2:31:18", "0"),
            "a 0/0 with reads for another allele",
        ),
        (
            ("chr19", 15878920, "T", "C", "GT:AD:DP:RGQ", "0/0:29,1:30:12", "0"),
            "a 0/0 below reference confidence 20",
        ),
    ],
)
def test_a_row_the_caller_was_not_sure_of_becomes_a_no_call(
    gatk_api, tmp_path, row, why
):
    """Neither a call nor reference: GenotypeGVCFs runs this pass at threshold 0, so
    the caller's own genotype reaches this function and the lane applies the bar."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([row]), _positions(tmp_path, [_SNV])
    )
    assert (rewritten, demoted) == (0, 1), why
    assert _genotype(_body(lines)[0]) == "./.", why


def test_one_stray_read_at_depth_is_still_reference(gatk_api, tmp_path):
    """The alignment lanes' allowance: from 20 reads up, 5% may show something else."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(
            _indel_rows(
                ("chr13", 48037782, "A", "C", "GT:AD:DP:RGQ", "0/0:29,1:30:60", "0")
            )
        ),
        _positions(tmp_path, [_INDEL]),
    )
    assert (rewritten, demoted) == (1, 0)


def test_every_base_of_a_multi_base_record_must_be_reference(gatk_api, tmp_path):
    """A deletion's REF spans seven bases; one of them not confidently reference means
    the deletion's absence is not known either."""
    rows = _indel_rows(("chr13", 48037782, "A", ".", "GT:DP:RGQ", "0/0:21:60"))
    rows[4] = ("chr13", 48037786, "G", ".", "GT:DP:RGQ", "0/0:21:5")
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(rows), _positions(tmp_path, [_INDEL])
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."


def test_a_base_missing_from_the_record_span_is_not_reference(gatk_api, tmp_path):
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([("chr13", 48037782, "A", ".", "GT:DP:RGQ", "0/0:21:60")]),
        _positions(tmp_path, [_INDEL]),
    )
    assert (rewritten, demoted) == (0, 1)


def test_a_reference_row_beside_a_no_call_row_is_a_no_call(gatk_api, tmp_path):
    """Review: a 0/0 row and a `./.` row at one position skipped the check."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(
            [
                ("chr19", 15878920, "T", ".", "GT:DP:RGQ", "0/0:30:99"),
                ("chr19", 15878920, "T", "C", "GT", "./."),
            ]
        ),
        _positions(tmp_path, [_SNV]),
    )
    assert (rewritten, demoted) == (0, 1)
    assert _body(lines) == [
        "chr19\t15878920\trs4020346\tT\tC\t.\t.\t.\tGT:DP\t./.:30\n"
    ]


def test_a_confident_call_is_left_as_gatk_wrote_it(gatk_api, tmp_path):
    called = _called(
        [
            (
                "chr13",
                48037782,
                "A",
                "AGGAGTCGGAGTC",
                "GT:AD:DP:GQ:PL",
                "0/1:10,10:20:99:300,0,300",
                "300.64",
            )
        ]
    )
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        called, _positions(tmp_path, [_INDEL])
    )
    assert (rewritten, demoted) == (0, 0)
    assert lines == called


def test_an_uncovered_position_is_pharmcats_record_uncalled(gatk_api, tmp_path):
    """No block in the gVCF: a no-call, and absent rather than uncertain."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([("chr13", 48037782, "A", ".", "GT", "./.")]),
        _positions(tmp_path, [_INDEL]),
    )
    assert (rewritten, demoted) == (0, 0)
    assert _body(lines) == [
        "chr13\t48037782\trs746071566\tAGGAGTC\tA,AGGAGTCGGAGTC\t.\t.\t.\tGT\t./.\n"
    ]


def test_a_position_with_a_variant_row_keeps_every_row(gatk_api, tmp_path):
    """A second record at the position saying non-reference means it is not reference."""
    called = _called(
        [
            ("chr2", 233760233, "C", ".", "GT:DP:RGQ", "0/0:30:99"),
            (
                "chr2",
                233760233,
                "CAT",
                "CATAT",
                "GT:AD:DP:GQ",
                "0/1:15,15:30:99",
                "250.6",
            ),
        ]
    )
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        called,
        _positions(tmp_path, [("chr2", 233760233, "rs3064744", "CAT", "C,CATAT")]),
    )
    assert (rewritten, demoted) == (0, 0)
    assert lines == called


def test_rows_outside_pharmcats_list_are_untouched_but_for_weak_calls(
    gatk_api, tmp_path
):
    """The other bases of a multi-base record come through the pass too. A reference
    row or a confident call there is left alone; a variant the caller was not sure of
    is a no-call, as it would have been dropped at GATK's default threshold rather than
    reaching PyPGx as a call."""
    called = _called(
        [
            ("chr1", 101, "G", ".", "GT:DP", "0/0:3"),
            (
                "chr1",
                102,
                "G",
                "A",
                "GT:AD:DP:GQ:PL",
                "0/1:15,15:30:99:300,0,300",
                "300.6",
            ),
            (
                "chr1",
                103,
                "G",
                "A",
                "GT:AD:DP:GQ:PL",
                "0/1:29,5:34:23:23,0,887",
                "15.63",
            ),
        ]
    )
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        called, _positions(tmp_path, [("chr1", 100, "rs1", "C", "T")])
    )
    assert (rewritten, demoted) == (0, 0)
    assert _body(lines)[:2] == _body(called)[:2]
    assert _genotype(_body(lines)[2]) == "./."


# --------------------------------------------------------------------------
# A deletion called upstream of a PharmCAT position (review, verified with GATK 4.7.0.0
# and PharmCAT end to end: DPYD rs72549303 came out TG/TG inside a het TTGTCTG>T)
# --------------------------------------------------------------------------
_DPYD = ("chr1", 97450065, "rs72549303", "TG", "T")


def _qual(line):
    return line.split("\t")[5]


def test_a_position_inside_an_upstream_deletion_is_not_reference(gatk_api, tmp_path):
    """GenotypeGVCFs with -L emits only records STARTING in an interval, so the
    deletion never reaches the PGx pass; the position comes out as a plain confident
    reference-block row. Only the gVCF's own record says otherwise."""
    rows = [
        ("chr1", 97450065, "T", ".", "GT:DP:RGQ", "0/0:51:99"),
        ("chr1", 97450066, "G", ".", "GT:DP:RGQ", "0/0:51:99"),
    ]
    contested = [("chr1", 97450060, 97450066, False)]
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(rows), _positions(tmp_path, [_DPYD]), contested
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."

    # Without the gVCF's record it would have been reference -- the finding itself.
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(rows), _positions(tmp_path, [_DPYD])
    )
    assert (rewritten, demoted) == (1, 0)


def test_a_forced_row_is_decided_by_the_gvcfs_own_records(gatk_api, tmp_path):
    """GATK's shape where a position's only other allele is a spanning deletion's `*`:
    ALT `.`, QUAL `inf`, RGQ the deletion's own GQ. Under a deletion the caller called,
    the record contests the position; under one it genotyped 0/0 with no reads for it
    -- HaplotypeCaller writes such records in repeats -- the position is reference, and
    review measured it no-called by the QUAL heuristic this replaced."""
    row = ("chr19", 15878920, "T", ".", "GT:DP:RGQ", "0/0:32:90", "inf")

    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([row]),
        _positions(tmp_path, [_SNV]),
        [("chr19", 15878917, 15878920, False)],
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."

    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([row]), _positions(tmp_path, [_SNV])
    )
    assert (rewritten, demoted) == (1, 0)
    assert _genotype(_body(lines)[0]) == "0/0"
    assert _qual(_body(lines)[0]) == "."


def test_a_no_call_never_carries_qual_inf(gatk_api, tmp_path):
    """PharmCAT stops on it: "Error parsing data: QUAL 'inf' is not a number"
    (review, with the demoted row `T . inf GT:DP:RGQ 0/0:28:15`)."""
    lines, _, _ = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(
            [
                ("chr19", 15878920, "T", ".", "GT:DP:RGQ", "0/0:28:15", "inf"),
                ("chr19", 15878921, "G", ".", "GT:DP:RGQ", "0/0:51:99", "inf"),
            ]
        ),
        _positions(tmp_path, [_SNV]),
    )
    assert [_qual(line) for line in _body(lines)] == [".", "."]


def test_a_covered_position_gatk_left_uncalled_is_not_absent(gatk_api, tmp_path):
    """Measured on the panel: chrX 154536168 `GT:DP:RGQ ./.:11:0` -- 11 reads, no call.
    It stays `./.`, but counts as covered-and-uncertain, not as "not covered"."""
    called = _called([("chr19", 15878920, "T", ".", "GT:DP:RGQ", "./.:11:0")])
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        called, _positions(tmp_path, [_SNV])
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."


@pytest.mark.parametrize(
    "record, contests",
    [
        # HaplotypeCaller's het deletion upstream of DPYD rs72549303.
        (
            "chr1\t97450060\t.\tTTGTCTG\tT,<NON_REF>\t500\t.\t.\tGT:AD:DP:GQ\t0/1:30,21,0:51:99",
            True,
        ),
        # A 0/0 with 2 of 31 reads for the deletion: beyond the 5% allowance.
        (
            "chr1\t97450060\t.\tTTGTCTG\tT,<NON_REF>\t0\t.\t.\tGT:AD:DP:GQ\t0/0:29,2,0:31:18",
            True,
        ),
        # One stray read in 30 is within it.
        (
            "chr1\t97450060\t.\tTTGTCTG\tT,<NON_REF>\t0\t.\t.\tGT:AD:DP:GQ\t0/0:29,1,0:30:60",
            False,
        ),
        # Hemizygous.
        (
            "chrX\t154532040\t.\tCAG\tC,<NON_REF>\t90\t.\t.\tGT:AD:DP:GQ\t1:0,9,0:9:90",
            True,
        ),
        # A reference block contests nothing, whatever it spans.
        (
            "chr1\t97450000\t.\tA\t<NON_REF>\t.\t.\tEND=97450100\tGT:DP:GQ\t0/0:40:99",
            False,
        ),
        # Reads for <NON_REF> are not reads for an allele the caller saw.
        (
            "chr1\t97450060\t.\tTTGTCTG\tT,<NON_REF>\t0\t.\t.\tGT:AD:DP:GQ\t0/0:29,0,9:38:30",
            False,
        ),
    ],
)
def test_which_gvcf_records_contest_reference(gatk_api, record, contests):
    spans = gatk_api.contested_spans([record + "\n"])
    f = record.split("\t")
    expected = [(f[0], int(f[1]), int(f[1]) + len(f[3]) - 1, False)] if contests else []
    assert spans == expected


def test_the_conversion_reads_the_gvcfs_own_records_across_pharmcats_spans(
    client, tools, gatk_api
):
    """By overlap, so a record starting upstream is returned; through the index."""
    resp = _post(client)
    assert resp.status_code == 200, resp.text

    reads = [
        argv
        for argv in tools.ran("bcftools", "view")
        if "-R" in argv and not argv[argv.index("-o") + 1].endswith("gene_records.txt")
    ]
    assert len(reads) == 1, tools.argvs()
    argv = reads[0]
    assert argv[argv.index("--regions-overlap") + 1] == "record"
    assert argv[-1].endswith("staged.vcf.gz")
    assert tools.span_beds[0].splitlines() == [
        f"{c}\t{p - 1}\t{p}" for c, p in PHARMCAT_POSITION_ROWS
    ]


def test_a_contested_position_reaches_the_merged_vcf_as_a_no_call(client, tools):
    chrom, pos = PHARMCAT_POSITION_ROWS[0]
    tools.span_records = [
        f"{chrom}\t{pos - 3}\t.\tGTCA\tG,<NON_REF>\t400\t.\t.\tGT:AD:DP:GQ\t0/1:15,15,0:30:99\n"
    ]

    body = _post(client).json()

    merged = tools.ran("bcftools", "concat")[0]
    rows = tools.rows_by_path[merged[merged.index("-o") + 1]]
    assert (chrom, pos, "./.") in rows, rows
    assert body["n_positions_uncertain"] == 1


def test_the_pgx_pass_has_the_last_word_at_its_positions(client, tools):
    """Measured: a record starting at a PharmCAT position and running past its interval
    comes out of both passes, and `concat -D` kept the variant pass's `1/1 GQ 15` over
    the PGx pass's no-call. The variant pass now loses every record at a position the
    PGx pass wrote a row for, before the concat."""
    chrom, pos = PHARMCAT_POSITION_ROWS[0]
    tools.variant_rows = [(chrom, pos, "1/1"), ("chr1", 1000)]

    resp = _post(client)
    assert resp.status_code == 200, resp.text

    merged = tools.ran("bcftools", "concat")[0]
    rows = tools.rows_by_path[merged[merged.index("-o") + 1]]
    assert [r for r in rows if (r[0], r[1]) == (chrom, pos)] == [(chrom, pos, "0/0")]
    assert ("chr1", 1000) in rows


def test_other_bases_inside_a_called_deletion_are_not_reference(gatk_api, tmp_path):
    """Measured through the endpoint: GATK's forced row at 97450066, a base PharmCAT
    does not list, sat inside a called het TTGTCTG>T as `0/0:51:99`. PharmCAT ignores
    the base; PyPGx reads the same file, so it is a no-call too."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(
            [
                ("chr1", 97450065, "T", ".", "GT:DP:RGQ", "0/0:51:99"),
                ("chr1", 97450066, "G", ".", "GT:DP:RGQ", "0/0:51:99", "inf"),
                ("chr1", 97450067, "C", ".", "GT:DP:RGQ", "0/0:51:99"),
            ]
        ),
        _positions(tmp_path, [_DPYD]),
        [("chr1", 97450060, 97450066, False)],
    )
    assert (rewritten, demoted) == (0, 1)
    assert [_genotype(line) for line in _body(lines)] == ["./.", "./.", "0/0"]
    assert [_qual(line) for line in _body(lines)] == [".", ".", "."]


# --------------------------------------------------------------------------
# `*` at a PharmCAT position (review, verified with GATK 4.7.0.0 and PharmCAT 3.4.0:
# rs17376848 came out A/A under a het GGAA>G anchored one base upstream)
# --------------------------------------------------------------------------
_RS17376848 = ("chr1", 97450068, "rs17376848", "A", "G")


@pytest.mark.parametrize(
    "row",
    [
        (
            "chr1",
            97450068,
            "A",
            "*",
            "GT:AD:DP:GQ:PL",
            "0/1:20,18:38:99:0,99,900",
            "45",
        ),
        ("chr1", 97450068, "A", "*", "GT:AD:DP:GQ:PL", "./.:20,18:38:99:0,99,900"),
    ],
)
def test_a_star_allele_never_reaches_pharmcat(gatk_api, tmp_path, row):
    """Beside a `*` row -- called or `./.` -- PharmCAT's preprocessor adds its own 0/0
    and reports reference. PharmCAT's own record with `./.` reads as missing."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([row]), _positions(tmp_path, [_RS17376848])
    )
    assert (rewritten, demoted) == (0, 1)
    assert _body(lines) == [
        "chr1\t97450068\trs17376848\tA\tG\t.\t.\t.\tGT:DP\t./.:38\n"
    ]


def test_a_call_covered_by_a_record_starting_upstream_is_a_no_call(gatk_api, tmp_path):
    """GATK drops the `*` of `C *,G 1/2` and writes `C G 0/1` with AD 0,15: the other
    haplotype is deleted, not reference. PharmCAT discarded it only because GT and AD
    disagree; the lane does not rely on that."""
    row = (
        "chr1",
        97078993,
        "C",
        "G",
        "GT:AD:DP:GQ:PL",
        "0/1:0,15:15:45:450,0,45",
        "400",
    )
    positions = _positions(tmp_path, [("chr1", 97078993, "rs1", "C", "G")])

    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([row]), positions, [("chr1", 97078991, 97078994, False)]
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."

    # A record starting AT the position is the row itself: the call stands.
    called = _called([row])
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        called, positions, [("chr1", 97078993, 97078993, False)]
    )
    assert (rewritten, demoted) == (0, 0)
    assert lines == called


# --------------------------------------------------------------------------
# What contests reference, allele by allele (review's D1 and D2)
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "record, expected",
    [
        # No genotype at all on a record with a real allele: the caller could not say.
        (
            "chr1\t97079003\t.\tTACG\tT,<NON_REF>\t0\t.\t.\tGT:AD:DP:GQ\t./.:20,5,0:25:0",
            [("chr1", 97079003, 97079006, False)],
        ),
        # Only the insertion of a multi-allelic record carried: insertion_only.
        (
            "chr1\t97079119\t.\tGGTG\tG,GGTGT,<NON_REF>\t500\t.\t.\tGT:AD:DP:GQ\t0/2:15,0,14,0:29:99",
            [("chr1", 97079119, 97079122, True)],
        ),
        # The deletion carried as well: not.
        (
            "chr1\t97079119\t.\tGGTG\tG,GGTGT,<NON_REF>\t500\t.\t.\tGT:AD:DP:GQ\t1/2:0,15,14,0:29:99",
            [("chr1", 97079119, 97079122, False)],
        ),
        # A plain insertion record.
        (
            "chr1\t97079119\t.\tG\tGT,<NON_REF>\t500\t.\t.\tGT:AD:DP:GQ\t0/1:15,14,0:29:99",
            [("chr1", 97079119, 97079119, True)],
        ),
    ],
)
def test_contested_spans_by_allele(gatk_api, record, expected):
    assert gatk_api.contested_spans([record + "\n"]) == expected


def test_an_insertion_does_not_contest_an_snv_under_it(gatk_api, tmp_path):
    """An insertion changes the identity of no reference base. Review: `GGTG G,GGTGT
    0/2` no-called the SNV at 97079121 inside the GGTG."""
    rows = [("chr1", 97079121, "T", ".", "GT:DP:RGQ", "0/0:30:60")]
    spans = [("chr1", 97079119, 97079122, True)]

    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(rows),
        _positions(tmp_path, [("chr1", 97079121, "rs1", "T", "C")]),
        spans,
    )
    assert (rewritten, demoted) == (1, 0)
    assert _genotype(_body(lines)[0]) == "0/0"


def test_an_insertion_still_contests_an_indel_record(gatk_api, tmp_path):
    """In a repeat an insertion can be written at any point of it, so a multi-base
    PharmCAT record under one is not reference."""
    rows = [
        ("chr1", 97079121, "T", ".", "GT:DP:RGQ", "0/0:30:60"),
        ("chr1", 97079122, "G", ".", "GT:DP:RGQ", "0/0:30:60"),
    ]
    spans = [("chr1", 97079119, 97079122, True)]

    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called(rows),
        _positions(tmp_path, [("chr1", 97079121, "rs1", "TG", "T")]),
        spans,
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."


# --------------------------------------------------------------------------
# Two readers: PharmCAT's file, and the general one PyPGx reads
# --------------------------------------------------------------------------
def test_a_confident_call_no_called_for_pharmcat_stays_for_pypgx(gatk_api, tmp_path):
    """Review measured the G of `C *,G 1/2` (GATK: `C G 0/1:0,15`) lost from what PyPGx
    reads. It matters most for CYP2D6: 157 PharmCAT positions, called by PyPGx."""
    row = (
        "chr1",
        97078993,
        "C",
        "G",
        "GT:AD:DP:GQ:PL",
        "0/1:0,15:15:45:450,0,45",
        "400",
    )
    called = _called([row])

    pharmcat, general, rewritten, demoted = gatk_api.judge_pgx_pass(
        called,
        _positions(tmp_path, [("chr1", 97078993, "rs1", "C", "G")]),
        [("chr1", 97078991, 97078994, False)],
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(pharmcat)[0]) == "./."
    assert _body(general) == _body(called)


@pytest.mark.parametrize(
    "row",
    [
        # A weak call: nobody should read it as a call.
        (
            "chr19",
            15878920,
            "T",
            "C",
            "GT:AD:DP:GQ:PL",
            "0/1:29,5:34:23:23,0,887",
            "15.63",
        ),
        # A `*` row the caller was not sure of.
        (
            "chr19",
            15878920,
            "T",
            "*",
            "GT:AD:DP:GQ:PL",
            "0/1:20,18:38:99:0,99,900",
            "0",
        ),
    ],
)
def test_an_evidence_no_call_is_a_no_call_for_everyone(gatk_api, tmp_path, row):
    pharmcat, general, _, demoted = gatk_api.judge_pgx_pass(
        _called([row]), _positions(tmp_path, [_SNV])
    )
    assert demoted == 1
    assert _body(general) == _body(pharmcat)
    assert _genotype(_body(general)[0]) == "./."


def test_the_conversion_returns_pharmcats_own_file(client, tools):
    """Beside the output (the work dir is gone once the request returns), holding the
    judged PGx pass alone; genotyped.vcf.gz is built from the general copy."""
    body = _post(client).json()

    path = body["pharmcat_vcf_path"]
    assert path.endswith(".genotyped.pharmcat.vcf.gz"), path
    assert os.path.dirname(path) == os.path.dirname(body["vcf_path"])
    written = [
        argv
        for argv in tools.ran("bcftools", "view")
        if argv[argv.index("-o") + 1] == path
    ]
    assert len(written) == 1 and written[0][-1].endswith(".pharmcat_alleles.vcf")
    assert [r[:2] for r in tools.rows_by_path[path]] == PHARMCAT_POSITION_ROWS


# ---------------------------------------------------------------------------
# Which PyPGx genes the gVCF has reads over, for /genotype
# ---------------------------------------------------------------------------
# The merged VCF keeps no reference blocks: outside PharmCAT's positions it holds
# variants only. Given a VCF without coverage evidence, the pypgx wrapper leaves
# uncalled every gene it has no genotype in -- which, here, is every gene the sample
# matches the reference over. So the conversion reads the blocks over PyPGx's genes
# and writes the alignment lanes' ##ZaroPGx_uncovered_genes= line
# (tests/test_pypgx_vcf_without_genotypes.py has the wrapper's side).


def _block(chrom, pos, end, gt="0/0", dp=30):
    return (
        f"{chrom}\t{pos}\t.\tA\t<NON_REF>\t.\t.\tEND={end}\t"
        f"GT:DP:GQ:MIN_DP:PL\t{gt}:{dp}:42:{dp}:0,42,600\n"
    )


def _merged_header(tools):
    merged = tools.ran("bcftools", "concat")[0]
    return tools.headers_by_path[merged[merged.index("-o") + 1]]


def test_the_merged_vcf_says_which_pypgx_genes_had_reads(client, tools, gatk_api):
    """CYP2D6 under a block with reads; CYP2E1 under GATK's zero-depth block (0/0, DP
    0), which says nothing was read; every other gene under nothing at all."""
    tools.gene_records = [
        _block("chr22", 42126000, 42200000),
        _block("chr10", 133500000, 133600000, dp=0),
    ]
    resp = _post(client)
    assert resp.status_code == 200, resp.text

    header = _merged_header(tools)
    line = next(h for h in header if h.startswith("##ZaroPGx_uncovered_genes="))
    uncovered = set(line.split("=", 1)[1].split(","))
    assert "CYP2D6" not in uncovered
    assert {"CYP2E1", "GSTM1", "GSTT1", "NAT1"} <= uncovered
    assert "##ZaroPGx_coverage_measured_on=gVCF" in header
    # PharmCAT's own file is not where PyPGx looks; it carries neither line.
    body = resp.json()
    assert tools.headers_by_path[body["pharmcat_vcf_path"]] == []


def test_the_genes_are_read_through_the_index_under_both_namings(client, tools):
    _post(client)

    reads = [
        argv
        for argv in tools.ran("bcftools", "view")
        if "-R" in argv and argv[argv.index("-o") + 1].endswith("gene_records.txt")
    ]
    assert len(reads) == 1, tools.argvs()
    argv = reads[0]
    assert argv[argv.index("--regions-overlap") + 1] == "record"
    assert argv[-1].endswith("staged.vcf.gz")
    bed = tools.gene_beds[0].splitlines()
    # PyPGx's own GRCh38 regions, BED-numbered as pysam's fetch reads them.
    assert "22\t42116498\t42155810" in bed and "chr22\t42116498\t42155810" in bed
    assert "chr22_KI270879v1_alt\t267307\t281486" in bed


def test_a_merge_that_lost_the_line_is_refused(client, tools):
    tools.concat_drops_headers = True
    resp = _post(client)
    assert resp.status_code == 500
    assert "ZaroPGx_uncovered_genes" in resp.json()["detail"]


@pytest.mark.parametrize(
    "key", ["ZaroPGx_positions_measured_for", "ZaroPGx_positions_without_reads"]
)
def test_a_merge_that_lost_a_positions_line_is_refused(client, tools, key):
    """Without either, the wrapper would trust every position of every gene it reads,
    as for a VCF made before the lines existed."""
    tools.concat_drops_prefixes = (f"##{key}=",)
    resp = _post(client)
    assert resp.status_code == 500, resp.text
    detail = resp.json()["detail"]
    assert key in detail and "ZaroPGx_uncovered_genes" not in detail


def test_an_uploads_own_zaropgx_lines_do_not_reach_the_output(client, tools):
    """A gVCF carrying its own coverage lines: GenotypeGVCFs copies them into both
    passes, and bcftools concat keeps the first file's line of a key, the upload's
    (measured on the demo's UGT1A1 exon 1: a planted measured-genes line replaced this
    run's). They are dropped from the staged copy, so the output holds this run's."""
    planted = GVCF_BYTES.replace(
        b"#CHROM",
        b"##ZaroPGx_uncovered_genes=.\n"
        b"##ZaroPGx_positions_without_reads=.\n"
        b"##ZaroPGx_positions_measured_for=MT-RNR1\n#CHROM",
    )
    tools.gene_records = [_block("chr2", 233759700, 233761100)]

    resp = _post(client, body=planted)

    assert resp.status_code == 200, resp.text
    assert len(tools.ran("bcftools", "reheader")) == 1
    header = [h for h in _merged_header(tools) if h.startswith("##ZaroPGx_")]
    keys = [h.split("=", 1)[0] for h in header]
    assert len(keys) == len(set(keys)) == 5, header
    assert "##ZaroPGx_positions_measured_for=MT-RNR1" not in header
    assert "##ZaroPGx_uncovered_genes=." not in header


def test_dropping_the_lines_keeps_every_other_header_byte(gatk_api, tools, tmp_path):
    """A sample name that is not UTF-8 (latin-1 here) in the #CHROM line: the header
    handed to bcftools reheader keeps it byte for byte, without the ZaroPGx line."""
    header = (
        b"##fileformat=VCFv4.2\n"
        b"##ZaroPGx_uncovered_genes=.\n"
        b"##contig=<ID=chr1>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tJos\xe9\n"
    )
    staged = tmp_path / "staged.vcf.gz"
    staged.write_bytes(gzip.compress(header + b"chr1\t1\t.\tG\t.\t.\t.\t.\tGT\t0/0\n"))

    assert gatk_api.drop_zaropgx_header_lines("job", str(staged), str(tmp_path)) == 1

    (reheader,) = tools.ran("bcftools", "reheader")
    written = Path(reheader[reheader.index("-h") + 1]).read_bytes()
    assert written == header.replace(b"##ZaroPGx_uncovered_genes=.\n", b"")


def test_a_line_hidden_behind_a_lone_cr_is_dropped(gatk_api, tools, tmp_path):
    """bcftools keeps a lone CR inside a header line, and GATK (htsjdk) ends a line
    there: measured in the gatk-api image, `##foo=bar\\r##ZaroPGx_uncovered_genes=FAKE`
    came out of GenotypeGVCFs as a ##ZaroPGx_ line of its own. The whole line goes."""
    header = (
        b"##fileformat=VCFv4.2\n"
        b"##foo=bar\r##ZaroPGx_uncovered_genes=.\n"
        b"##contig=<ID=chr1>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    staged = tmp_path / "staged.vcf.gz"
    staged.write_bytes(gzip.compress(header + b"chr1\t1\t.\tG\t.\t.\t.\t.\tGT\t0/0\n"))

    assert gatk_api.drop_zaropgx_header_lines("job", str(staged), str(tmp_path)) == 1

    (reheader,) = tools.ran("bcftools", "reheader")
    written = Path(reheader[reheader.index("-h") + 1]).read_bytes()
    assert written == header.replace(b"##foo=bar\r##ZaroPGx_uncovered_genes=.\n", b"")


def test_an_upload_without_zaropgx_lines_is_not_reheadered(client, tools):
    assert _post(client).status_code == 200
    assert tools.ran("bcftools", "reheader") == []


SPANS = [
    ("22", 42116498, 42155810, "CYP2D6"),
    ("10", 133517362, 133549123, "CYP2E1"),
    ("22_KI270879v1_alt", 267307, 281486, "GSTT1"),
]


@pytest.mark.parametrize(
    "record, covered",
    [
        (_block("chr22", 42116000, 42117000), {"CYP2D6"}),  # starts upstream
        (_block("chr22", 42100000, 42116498), set()),  # ends where the gene starts
        (_block("chr22", 42120000, 42121000, dp=0), set()),  # no reads
        (_block("chr22", 42120000, 42121000, gt="./."), set()),
        (_block("22", 42120000, 42121000), {"CYP2D6"}),  # b37-style naming
        (_block("chr22_KI270879v1_alt", 270000, 270100), {"GSTT1"}),
        # A variant row: no END, its REF is its extent; DP decides.
        ("chr10\t133530000\t.\tA\tG,<NON_REF>\t50\t.\t.\tGT:DP\t0/1:20\n", {"CYP2E1"}),
        # A block with MIN_DP but no DP, and a call with neither: taken at its GT.
        (
            "chr10\t133530000\t.\tA\t<NON_REF>\t.\t.\tEND=133530100\tGT:MIN_DP\t0/0:0\n",
            set(),
        ),
        ("chr10\t133530000\t.\tA\tG\t50\t.\t.\tGT\t1/1\n", {"CYP2E1"}),
    ],
)
def test_which_gvcf_records_show_reads_over_a_gene(gatk_api, record, covered):
    uncovered = gatk_api.genes_without_gvcf_reads([record], SPANS)
    assert set(uncovered) == {"CYP2D6", "CYP2E1", "GSTT1"} - covered


def _lexicon_positions(gatk_api):
    root = REPO_ROOT / "lexicon"
    return gatk_api.pypgx_gene_positions_grch38(
        root / "gene-table.csv", root / "allele-table.csv"
    )


def test_a_neighbours_block_covers_a_region_not_its_positions(gatk_api):
    """Reads over UGT1A1's exon 1 only, as a panel's gVCF has them. UGT1A4's and
    UGT1A6's regions span that exon, so they are not uncovered genes; none of their
    own positions is under the block, and the conversion names every one of them."""
    positions = _lexicon_positions(gatk_api)
    spans = [
        s
        for s in gatk_api.pypgx_gene_spans_grch38(gatk_api.pypgx_gene_table_path())
        if s[3] in ("UGT1A1", "UGT1A4", "UGT1A6", "CYP2E1")
    ]
    wanted = {g: positions[g] for g in ("UGT1A1", "UGT1A4", "UGT1A6", "CYP2E1")}
    uncovered, without = gatk_api.gvcf_reads_over(
        [
            _block("chr2", 233759700, 233761100),
            _block("chr2", 233761101, 233790000, dp=0),  # GATK's zero-depth block
        ],
        spans,
        wanted,
    )
    assert uncovered == ["CYP2E1"]
    assert without == {
        "UGT1A4": [s + 1 for _, s, _ in positions["UGT1A4"]],
        "UGT1A6": [233693631],
    }


def test_a_position_under_a_block_without_reads_is_named(gatk_api):
    positions = {"CYP2E1": [("10", 133526100, 133526101), ("10", 133535368, 133535369)]}
    spans = [("10", 133517362, 133549123, "CYP2E1")]
    uncovered, without = gatk_api.gvcf_reads_over(
        [
            _block("chr10", 133520000, 133530000),
            _block("chr10", 133530001, 133540000, dp=0),
        ],
        spans,
        positions,
    )
    assert uncovered == [] and without == {"CYP2E1": [133535369]}
    # A variant row with reads, its REF over the position, reads it.
    variant = "chr10\t133535368\t.\tGA\tG,<NON_REF>\t50\t.\t.\tGT:DP\t0/1:20\n"
    _, without = gatk_api.gvcf_reads_over(
        [_block("chr10", 133520000, 133530000), variant], spans, positions
    )
    assert without == {}


def test_the_merged_vcf_names_positions_without_reads(client, tools, gatk_api):
    tools.gene_records = [_block("chr2", 233759700, 233761100)]
    resp = _post(client)
    assert resp.status_code == 200, resp.text
    line = next(
        h
        for h in _merged_header(tools)
        if h.startswith("##ZaroPGx_positions_without_reads=")
    )
    unread = dict(item.split(":") for item in line.split("=", 1)[1].split(","))
    assert unread["UGT1A6"] == "233693631"
    assert "UGT1A1" not in unread  # all four of its positions under the block
    assert "CYP2E1" not in unread  # no reads at all: an uncovered gene instead
    # And the genes whose positions were measured: the lexicon's 85, not MT-RNR1,
    # which it leaves out, so /genotype does not take MT-RNR1's for read.
    line = next(
        h
        for h in _merged_header(tools)
        if h.startswith("##ZaroPGx_positions_measured_for=")
    )
    measured = line.split("=", 1)[1].split(",")
    assert measured == sorted(_lexicon_positions(gatk_api))
    assert len(measured) == 85 and "UGT1A6" in measured and "MT-RNR1" not in measured


def test_the_allele_table_is_found_beside_the_module_or_in_the_repo(gatk_api):
    path = gatk_api.pypgx_allele_table_path()
    assert os.path.samefile(path, REPO_ROOT / "lexicon" / "allele-table.csv")
    dockerfile = (REPO_ROOT / "docker" / "gatk-api" / "Dockerfile.gatk-api").read_text()
    assert "COPY lexicon/allele-table.csv /app/pypgx-allele-table.csv" in dockerfile


def test_the_gene_table_is_found_beside_the_module_or_in_the_repo(gatk_api):
    path = gatk_api.pypgx_gene_table_path()
    assert os.path.samefile(path, REPO_ROOT / "lexicon" / "gene-table.csv")
    spans = gatk_api.pypgx_gene_spans_grch38(path)
    assert ("22", 42116498, 42155810, "CYP2D6") in spans
    assert len(spans) == 92


def _gvcf_with_contigs(*contigs):
    head, chrom = GVCF_BYTES.split(b"#CHROM", 1)
    lines = b"".join(f"##contig=<ID={c},length=1000>\n".encode() for c in contigs)
    return head + lines + b"#CHROM" + chrom


@pytest.mark.parametrize(
    "contigs, line",
    [
        (("chr1", "chr22"), "##ZaroPGx_genes_off_reference=GSTT1:22_KI270879v1_alt"),
        (("chr1", "chr22", "chr22_KI270879v1_alt"), "##ZaroPGx_genes_off_reference=."),
        # No ##contig lines: nothing to tell from.
        ((), "##ZaroPGx_genes_off_reference=."),
    ],
)
def test_a_gene_off_the_gvcfs_reference_is_named(client, tools, contigs, line):
    """GSTT1 is on 22_KI270879v1_alt in PyPGx's GRCh38. A gVCF made against a GRCh38
    without ALT contigs has no reads there because none could map there, which is not
    "not sequenced, or both copies deleted"."""
    resp = _post(client, body=_gvcf_with_contigs(*contigs))
    assert resp.status_code == 200, resp.text
    assert line in _merged_header(tools)


def test_the_header_contigs_are_read_with_or_without_chr(gatk_api, tmp_path):
    path = tmp_path / "h.vcf.gz"
    path.write_bytes(gzip.compress(_gvcf_with_contigs("1", "22")))
    assert gatk_api.vcf_header_contigs(str(path)) == ["1", "22"]
    assert gatk_api.genes_off_reference(["1", "22"], SPANS) == {
        "GSTT1": "22_KI270879v1_alt"
    }
    assert gatk_api.genes_off_reference([], SPANS) == {}


# --------------------------------------------------------------------------
# The reference-confidence allele, in the spelling GenotypeGVCFs reads
# (normalize_gvcf_symbolic_allele, gvcf_symbolic_flavour, normalize_staged_gvcf)
#
# MEASURED, GATK 4.7.0.0 on a synthetic hg38 gVCF over PharmCAT's own 1,226 positions:
#
# * a `<*>` file renamed to `<NON_REF>` genotypes clean -- exit 0 in 2.3 s, 1,362 rows,
#   no symbolic allele left in any ALT, and under the lane's own thresholds 1,361 rows
#   read `reference` and 1 `variant` (the CYP2C19*2 1/1 the file carried).
# * the same file with the symbolic allele missing from its ONE variant record dies
#   with "A USER ERROR has occurred: The list of input alleles must contain <NON_REF>
#   as an allele but that is not the case at position 94781859" -- after writing 115
#   rows. That is why the audit runs here and not as a probe: GATK's own failure leaves
#   a truncated VCF behind, and this endpoint's contract is a real conversion or a loud
#   refusal, never a quiet partial one.
# * `bcftools convert --gvcf2vcf` keeps `<*>` on every row it writes (86,227 of them
#   from 1,225 blocks, one per base), so it is not the alternative. See the note above
#   /gvcf-to-vcf, which records the same result for a GATK file.
# --------------------------------------------------------------------------

_STAR_BLOCK = b"chr10\t94761900\t.\tC\t<*>\t0\t.\tEND=94762000\tGT:GQ:MIN_DP:PL\t0/0:50:30:0,150,1500\n"
_STAR_VARIANT = b"chr10\t94781859\trs4244285\tG\tA,<*>\t50\tPASS\t.\tGT:GQ:DP:AD:PL\t1/1:45:32:0,32,0:450,120,0,990,990,990\n"
_COLUMNS = b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTH\n"
_STAR_DECLARATION = (
    b'##ALT=<ID=*,Description="Represents any possible alternative allele">\n'
)
_NON_REF_DECLARATION = (
    b'##ALT=<ID=NON_REF,Description="Represents any possible alternative allele">\n'
)


def _normalize(gatk_api, lines):
    """(the lines written, the report) for one run of the pure normalizer."""
    written = []
    report = gatk_api.normalize_gvcf_symbolic_allele(lines, written.append)
    return written, report


def test_the_star_allele_is_renamed_to_gatks_in_the_alt_column(gatk_api):
    written, report = _normalize(
        gatk_api, [b"##fileformat=VCFv4.2\n", _COLUMNS, _STAR_BLOCK, _STAR_VARIANT]
    )

    assert report["renamed"] == 2, "both the block and the variant record carry it"
    assert report["without_symbolic"] == 0
    body = b"".join(written)
    assert b"<*>" not in body
    assert body.count(b"<NON_REF>") == 2
    # The variant's real allele keeps its place, and keeps it FIRST: `A,<NON_REF>` is
    # what GATK reads, and `<NON_REF>,A` would renumber the genotype's alleles.
    assert b"G\tA,<NON_REF>\t50\tPASS" in body


def test_only_the_alt_column_is_touched(gatk_api):
    """A `<*>` anywhere else is data, and rewriting the line would edit it.

    The ID column here is the one a record would carry a symbolic allele in by
    accident; the sample column is the one where editing it would corrupt a genotype.
    Neither is the ALT column, so neither may change -- and because this record's ALT
    carries no symbolic allele at all, it must also be counted as an offender.
    """
    record = b"chr10\t94781859\t<*>\tG\tA\t50\tPASS\tNOTE=<*>\tGT:FT\t0/1:<*>\n"
    written, report = _normalize(gatk_api, [_COLUMNS, record])

    assert written[-1] == record, "the record must come through byte-for-byte"
    assert report["renamed"] == 0
    assert report["without_symbolic"] == 1
    assert report["offenders"] == ["chr10:94781859"]


def test_a_gatk_file_comes_through_unchanged(gatk_api):
    lines = [
        b"##fileformat=VCFv4.2\n",
        _NON_REF_DECLARATION,
        _COLUMNS,
        b"chr10\t94761900\t.\tC\t<NON_REF>\t0\t.\tEND=94762000\tGT:GQ\t0/0:50\n",
    ]
    written, report = _normalize(gatk_api, list(lines))

    assert written == lines, "nothing may be rewritten and nothing added"
    assert report["renamed"] == 0
    assert report["already_gatk"] == 1
    assert report["declared"] is False


def test_the_non_ref_declaration_is_added_once_when_the_file_lacks_it(gatk_api):
    """A renamed file must declare the allele its records now use.

    Added at the #CHROM line, which is the last header line there is -- after it the
    records start, and a declaration below them is not a declaration.
    """
    written, report = _normalize(
        gatk_api, [b"##fileformat=VCFv4.2\n", _STAR_DECLARATION, _COLUMNS, _STAR_BLOCK]
    )

    assert report["declared"] is True
    body = b"".join(written)
    assert body.count(_NON_REF_DECLARATION) == 1
    assert body.index(_NON_REF_DECLARATION) < body.index(_COLUMNS)
    # The file's own `##ALT=<ID=*>` line is left alone: bcftools writes it for a
    # spanning deletion too, so removing it would be editing a header on a guess.
    assert _STAR_DECLARATION in body


def test_an_existing_declaration_is_not_duplicated(gatk_api):
    written, report = _normalize(
        gatk_api, [_NON_REF_DECLARATION, _COLUMNS, _STAR_BLOCK]
    )

    assert report["declared"] is False
    assert b"".join(written).count(_NON_REF_DECLARATION) == 1


def test_the_rename_is_idempotent(gatk_api):
    once, _ = _normalize(gatk_api, [b"##fileformat=VCFv4.2\n", _COLUMNS, _STAR_BLOCK])
    twice, report = _normalize(gatk_api, list(once))

    assert twice == once, "a second pass must change nothing"
    assert report["renamed"] == 0
    assert report["already_gatk"] == 1


def test_records_with_no_symbolic_allele_are_counted_and_the_first_few_named(gatk_api):
    """The audit GenotypeGVCFs cannot do for us without writing output first.

    Only a bounded number are named -- enough to recognise the file, short enough to
    read in an error -- so the count has to carry the rest.
    """
    plain = [
        b"chr10\t%d\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\n" % pos
        for pos in (94781859, 94781860, 94781861, 94781862, 94781863)
    ]
    _, report = _normalize(gatk_api, [_COLUMNS, _STAR_BLOCK] + plain)

    assert report["renamed"] == 1
    assert report["without_symbolic"] == 5
    assert report["offenders"] == ["chr10:94781859", "chr10:94781860", "chr10:94781861"]
    assert len(report["offenders"]) == gatk_api.GVCF_SYMBOLIC_OFFENDERS_NAMED


def test_a_truncated_record_is_counted_as_carrying_no_symbolic_allele(gatk_api):
    """Fail closed: a row this cannot read is a row GenotypeGVCFs might still try to."""
    short = b"chr10\t94781859\t.\tG\n"
    written, report = _normalize(gatk_api, [_COLUMNS, short])

    assert written[-1] == short
    assert report["without_symbolic"] == 1


def _write_gvcf(path, records, declaration=_STAR_DECLARATION, gzipped=True):
    text = b"##fileformat=VCFv4.2\n" + declaration + _COLUMNS + b"".join(records)
    path.write_bytes(gzip.compress(text) if gzipped else text)
    return path


def test_the_flavour_probe_reads_the_records_not_the_header(gatk_api, tmp_path):
    """A GenotypeGVCFs output declares `##ALT=<ID=NON_REF>` with no such allele left in
    any record, so the declaration is evidence of nothing -- the same trap
    app/api/utils/file_processor.py's `_gvcf_symbolic_allele` documents.
    """
    genotyped = _write_gvcf(
        tmp_path / "genotyped.vcf.gz",
        [b"chr10\t94781859\t.\tG\tA\t500\tPASS\t.\tGT:AD:DP\t0/1:20,18:38\n"],
        declaration=_NON_REF_DECLARATION,
    )

    assert gatk_api.gvcf_symbolic_flavour(str(genotyped)) is None


@pytest.mark.parametrize(
    "records,expected",
    [
        ([_STAR_BLOCK], b"<*>"),
        (
            [b"chr10\t94761900\t.\tC\t<NON_REF>\t0\t.\tEND=94762000\tGT\t0/0\n"],
            b"<NON_REF>",
        ),
    ],
    ids=["star", "non_ref"],
)
def test_the_flavour_probe_names_the_allele_the_records_use(
    gatk_api, tmp_path, records, expected
):
    path = _write_gvcf(tmp_path / "probe.vcf.gz", records)

    assert gatk_api.gvcf_symbolic_flavour(str(path)) == expected


def test_the_flavour_probe_reads_a_plain_uncompressed_file_too(gatk_api, tmp_path):
    """The staged copy is bgzipped, but this must not depend on that: the probe picks
    its opener from the magic bytes, like `drop_zaropgx_header_lines` beside it."""
    path = _write_gvcf(tmp_path / "probe.vcf", [_STAR_BLOCK], gzipped=False)

    assert gatk_api.gvcf_symbolic_flavour(str(path)) == b"<*>"


def test_the_flavour_probe_is_bounded(gatk_api, tmp_path):
    """It must not read a whole-genome gVCF to answer a question about its shape."""
    filler = [
        b"chr10\t%d\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\n" % (94761900 + offset)
        for offset in range(gatk_api.GVCF_FLAVOUR_PROBE_RECORDS + 5)
    ]
    path = _write_gvcf(tmp_path / "late.vcf.gz", filler + [_STAR_BLOCK])

    assert gatk_api.gvcf_symbolic_flavour(str(path)) is None, "beyond the budget"
    assert (
        gatk_api.gvcf_symbolic_flavour(str(path), limit=len(filler) + 1) == b"<*>"
    ), "and found when the budget reaches it"


def test_staging_leaves_a_gatk_gvcf_byte_for_byte_alone(
    gatk_api, tmp_path, monkeypatch
):
    """The common case must not pay for this. A full decompress-and-recompress of a
    whole-genome gVCF is minutes, and a GATK file needs none of it."""
    staged = _write_gvcf(
        tmp_path / "staged.vcf.gz",
        [b"chr10\t94761900\t.\tC\t<NON_REF>\t0\t.\tEND=94762000\tGT\t0/0\n"],
        declaration=_NON_REF_DECLARATION,
    )
    before = staged.read_bytes()
    tools = FakeTools()
    monkeypatch.setattr(gatk_api, "subprocess", tools)

    assert gatk_api.normalize_staged_gvcf("job", str(staged), str(tmp_path)) is None
    assert staged.read_bytes() == before
    assert tools.argvs() == [], "no tool may run for a file that needs no rename"


def test_staging_renames_a_star_gvcf_in_place_and_reports_it(
    gatk_api, tmp_path, monkeypatch
):
    staged = _write_gvcf(tmp_path / "staged.vcf.gz", [_STAR_BLOCK, _STAR_VARIANT])
    tools = FakeTools()
    monkeypatch.setattr(gatk_api, "subprocess", tools)

    report = gatk_api.normalize_staged_gvcf("job", str(staged), str(tmp_path))

    assert report["renamed"] == 2
    assert report["flavour"] == "<*>"
    # In place: what the next step indexes and genotypes is the renamed file.
    rewritten = gzip.decompress(staged.read_bytes())
    assert b"<*>" not in rewritten
    assert rewritten.count(b"<NON_REF>") == 2
    assert _NON_REF_DECLARATION in rewritten
    # Written through bgzip rather than to a plain file: an uncompressed whole-genome
    # gVCF is tens of gigabytes of scratch.
    assert tools.ran("bgzip", "-c"), tools.argvs()


def test_a_star_gvcf_with_a_record_lacking_the_allele_is_refused_before_gatk_runs(
    gatk_api, tmp_path, monkeypatch
):
    """MEASURED: GenotypeGVCFs writes 115 rows and THEN dies on such a record. The
    refusal has to happen here, where no output exists yet to be truncated.
    """
    staged = _write_gvcf(
        tmp_path / "staged.vcf.gz",
        [_STAR_BLOCK, b"chr10\t94781859\trs4244285\tG\tA\t50\tPASS\t.\tGT\t1/1\n"],
    )
    before = staged.read_bytes()
    tools = FakeTools()
    monkeypatch.setattr(gatk_api, "subprocess", tools)

    with pytest.raises(HTTPException) as caught:
        gatk_api.normalize_staged_gvcf("job", str(staged), str(tmp_path))

    assert caught.value.status_code == 422
    detail = caught.value.detail
    assert "chr10:94781859" in detail, "the operator needs the position"
    assert "1 of its record carries" in detail, "the plural reads as a typo"
    assert "must contain NON_REF" in detail, "and GATK's own sentence"
    # Why renaming is not the answer here, so nobody tries to make it one.
    assert "inventing data" in detail
    assert staged.read_bytes() == before, "the staged file must be left as it was"
    assert tools.genotype_calls() == [], "nothing may be genotyped"


def test_a_failed_bgzip_is_refused_rather_than_half_written(
    gatk_api, tmp_path, monkeypatch
):
    staged = _write_gvcf(tmp_path / "staged.vcf.gz", [_STAR_BLOCK])
    before = staged.read_bytes()
    tools = FakeTools()
    tools.failing[("bgzip", "-c")] = 1
    monkeypatch.setattr(gatk_api, "subprocess", tools)

    with pytest.raises(HTTPException) as caught:
        gatk_api.normalize_staged_gvcf("job", str(staged), str(tmp_path))

    assert caught.value.status_code == 500
    assert "bgzip exited 1" in caught.value.detail
    assert staged.read_bytes() == before


# --------------------------------------------------------------------------
# A GRCh37 gVCF: PharmCAT's positions expressed in the file's own build
# (_is_grch37, grch37_positions_path, derive_grch37_positions)
#
# This is what made a GRCh37 gVCF refusable. The lane's value is the
# reference-confidence pass over PharmCAT's own position list, that list is GRCh38-only,
# and genotyping a GRCh37 file at GRCh38 positions selects the wrong loci SILENTLY --
# GATK checks an interval list against the reference dictionary, not against biology.
#
# MEASURED 2026-11-12 with UCSC's hg38ToHg19 chain and Picard LiftoverVcf at -Xmx4g (3g
# OOMs): all 1,226 positions lift GRCh38 -> GRCh37, and all 1,226 lift BACK to the exact
# same GRCh38 coordinate. 0 rejected and 0 moved either way; 7 lift by REF/ALT swap,
# which costs nothing because only the coordinates are read (GATK takes the file as an
# interval list). The whole conversion was then run on a synthetic GRCh37 gVCF: 1,226 of
# 1,226 positions called, the PharmCAT sidecar out in GRCh38 (chr1:97078987) and the
# merged VCF still in GRCh37 (chr1:97544543) for main.nf to lift.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("build", ["GRCh37", "grch37", "hg19", "b37", " HG19 "])
def test_a_grch37_build_name_is_recognized_in_every_spelling(gatk_api, build):
    """The app sends what its header inspector detected and main.nf passes it through, so
    all three spellings arrive. Matched the way main.nf's own liftover gate matches them,
    so the two cannot disagree about which files get lifted."""
    assert gatk_api._is_grch37(build) is True


@pytest.mark.parametrize("build", ["GRCh38", "hg38", "", None, "t2t", "chm13"])
def test_anything_else_is_not_treated_as_grch37(gatk_api, build):
    """Fail-safe direction: an unrecognized build uses the list as PharmCAT ships it,
    which is the behaviour from before this existed."""
    assert gatk_api._is_grch37(build) is False


def test_the_derived_list_is_keyed_on_the_grch38_lists_own_digest(gatk_api, tmp_path):
    """What makes a PharmCAT bump safe. A new position list has a new digest, so it
    derives a new file and the stale one is simply never named again -- the alternative
    is a cached GRCh37 list from last release silently deciding this release's calls."""
    positions = tmp_path / "pharmcat_positions.vcf"
    positions.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    first = gatk_api.grch37_positions_path(str(positions), "a" * 64)
    second = gatk_api.grch37_positions_path(str(positions), "b" * 64)

    assert first != second
    assert first.endswith("pharmcat_positions.GRCh37.aaaaaaaaaaaa.vcf")
    # Beside the list it came from, so one reference tree holds both.
    assert os.path.dirname(first) == str(tmp_path)


def test_a_partial_lift_is_refused_rather_than_genotyped_over(
    gatk_api, tmp_path, tools
):
    """ALL-OR-NOTHING. A dropped position would come back a no-call with nothing in the
    output to explain it, so a shortfall is an error rather than a smaller list."""
    positions = tmp_path / "pharmcat_positions.vcf"
    positions.write_text(
        "##fileformat=VCFv4.2\n"
        "chr1\t100\trs1\tA\tG\t.\tPASS\tPX=X\tGT\t0/0\n"
        "chr1\t200\trs2\tC\tT\t.\tPASS\tPX=X\tGT\t0/0\n",
        encoding="utf-8",
    )
    chain = tmp_path / "hg38ToHg19.over.chain.gz"
    chain.write_bytes(b"\x1f\x8b" + b"\x00" * 8)
    work = tmp_path / "work"
    work.mkdir()

    # The lift "succeeds" but keeps one of the two positions.
    def lift(job_label, argv, description):
        out = argv[argv.index("-O") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("##fileformat=VCFv4.2\nchr1\t50\trs1\tA\tG\t.\tPASS\t.\tGT\t0/0\n")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gatk_api, "_run_tool", lift)
        mp.setattr(gatk_api, "pinned_mismatch", lambda *a, **k: None)
        mp.setitem(gatk_api.LIFTOVER_CHAIN_PATHS, ("GRCh38", "GRCh37"), str(chain))
        mp.setitem(gatk_api.REFERENCE_PATHS, "hg19", str(positions))
        mp.setattr(gatk_api, "ensure_sequence_dictionary", lambda path: None)
        with pytest.raises(HTTPException) as caught:
            gatk_api.derive_grch37_positions("job", str(positions), str(work))

    assert caught.value.status_code == 500
    detail = caught.value.detail
    assert "yielded 1" in detail, detail
    assert "no-call with nothing in the output to explain it" in detail


def test_a_missing_reverse_chain_is_named_rather_than_guessed_at(gatk_api, tmp_path):
    positions = tmp_path / "pharmcat_positions.vcf"
    positions.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(
            gatk_api.LIFTOVER_CHAIN_PATHS,
            ("GRCh38", "GRCh37"),
            str(tmp_path / "absent.chain.gz"),
        )
        with pytest.raises(HTTPException) as caught:
            gatk_api.derive_grch37_positions("job", str(positions), str(tmp_path))

    assert caught.value.status_code == 400
    assert "liftover chain is not staged" in caught.value.detail


def test_a_tampered_reverse_chain_is_refused(gatk_api, tmp_path):
    """The chain is read from a shared mount where anything could have replaced it, so
    it is checked against its pin before use -- the same contract /liftover-vcf has for
    the forward chain."""
    positions = tmp_path / "pharmcat_positions.vcf"
    positions.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    chain = tmp_path / "hg38ToHg19.over.chain.gz"
    chain.write_bytes(b"not the chain")

    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(gatk_api.LIFTOVER_CHAIN_PATHS, ("GRCh38", "GRCh37"), str(chain))
        with pytest.raises(HTTPException) as caught:
            gatk_api.derive_grch37_positions("job", str(positions), str(tmp_path))

    assert caught.value.status_code == 500
    assert "liftover chain" in caught.value.detail.lower()


def test_counting_records_reads_plain_and_gzipped(gatk_api, tmp_path):
    """The all-or-nothing guard and the cache-hit check both rest on this count."""
    plain = tmp_path / "a.vcf"
    # A trailing blank line is not a record.
    plain.write_text("##h\n#CHROM\nchr1\t1\t.\tA\tG\t.\t.\t.\n\n", encoding="utf-8")
    squashed = tmp_path / "b.vcf.gz"
    squashed.write_bytes(gzip.compress(plain.read_bytes()))

    assert gatk_api.count_vcf_records(str(plain)) == 1
    assert gatk_api.count_vcf_records(str(squashed)) == 1
    assert gatk_api.count_vcf_records(str(tmp_path / "absent.vcf")) == 0


def test_counting_records_is_defined_once():
    """It was defined twice; the second replaced the first at import, and the two
    disagreed on blank lines, so the one a reader found first was not the one run."""
    source = (
        Path(__file__).resolve().parents[1] / "docker" / "gatk-api" / "gatk_api.py"
    ).read_text(encoding="utf-8")
    assert source.count("\ndef count_vcf_records(") == 1


def test_the_step_row_says_the_rename_happened(client, tools, gatk_api, monkeypatch):
    """The report's only source for the rename sentence is the step row.

    `app/utils/gvcf_provenance.py` renders "that allele was renamed in N records" from
    `symbolic_allele_renamed_from` and `n_symbolic_alleles_renamed`, and reads both off
    the JobStep -- never off this endpoint's response, which nothing stores. They were
    in the response and not in `output_data`, so the sentence could not render for any
    DeepVariant-flavoured gVCF. Measured on a real one: the service logged "renamed
    1,140,050 <*> reference-confidence allele(s) to <NON_REF>" and the delivered report
    said nothing about a rename, while docs/user/file-formats.md promises it does. The
    reader is owed it -- the file that was genotyped is not byte-for-byte the one they
    uploaded.

    The normalizer is stubbed rather than fed a `<*>` file, because the tool fixture
    stages through a fake `bcftools view` that keeps only header lines: the rename
    itself has its own tests above, and what is under test here is the wiring from its
    report to the step row.
    """
    completed = {}

    class RecordingJobClient:
        def __init__(self, *args, **kwargs):
            pass

        async def start_step(self, *args, **kwargs):
            return None

        async def log_progress(self, *args, **kwargs):
            return None

        async def complete_step(self, message, output_data=None):
            completed["output_data"] = output_data

    monkeypatch.setattr(gatk_api, "JobClient", RecordingJobClient)
    monkeypatch.setattr(
        gatk_api,
        "normalize_staged_gvcf",
        lambda *a, **k: {"flavour": "<*>", "renamed": 1140050, "without_symbolic": 0},
    )
    tools.pgx_rows = PHARMCAT_POSITION_ROWS[:3]

    body = _post(client, job_id="job-rename").json()

    assert completed, "complete_step was never called"
    output_data = completed["output_data"]
    assert output_data["symbolic_allele_renamed_from"] == "<*>"
    assert output_data["n_symbolic_alleles_renamed"] == 1140050
    assert (
        output_data["symbolic_allele_renamed_from"]
        == body["symbolic_allele_renamed_from"]
    )
    assert (
        output_data["n_symbolic_alleles_renamed"] == body["n_symbolic_alleles_renamed"]
    )


def test_a_gatk_file_claims_no_rename_on_the_step_row(
    client, tools, gatk_api, monkeypatch
):
    """Nothing is renamed for GATK's own spelling, and the row must say so with
    nothing rather than with a zero that reads as "we rewrote it, 0 times"."""
    completed = {}

    class RecordingJobClient:
        def __init__(self, *args, **kwargs):
            pass

        async def start_step(self, *args, **kwargs):
            return None

        async def log_progress(self, *args, **kwargs):
            return None

        async def complete_step(self, message, output_data=None):
            completed["output_data"] = output_data

    monkeypatch.setattr(gatk_api, "JobClient", RecordingJobClient)
    tools.pgx_rows = PHARMCAT_POSITION_ROWS[:3]

    _post(client, job_id="job-gatk")

    assert completed["output_data"]["symbolic_allele_renamed_from"] in (None, "")


def test_the_step_row_says_which_build_the_positions_were_expressed_in(
    client, tools, gatk_api, monkeypatch
):
    """A GRCh37 gVCF is genotyped over a lifted copy of PharmCAT's list and the result
    lifted back. gvcf_provenance.py renders a paragraph saying exactly that from
    `positions_expressed_in` off the step row -- "the reader is owed that", as its own
    comment puts it, because the positions this run emitted reference calls over are
    not the ones PharmCAT ships. The key was in the response body only, so the
    paragraph never rendered: measured on a real GRCh37 run, whose report described the
    genotyping and said nothing about the projection or the lift back.

    The conversion is stubbed, as in the rename test above: the projection, its chain
    pin and its refusal to genotype over a partial list are tested where they live, and
    what is under test here is the wiring from the worker's result to the row.
    """
    completed = {}

    class RecordingJobClient:
        def __init__(self, *args, **kwargs):
            pass

        async def start_step(self, *args, **kwargs):
            return None

        async def log_progress(self, *args, **kwargs):
            return None

        async def complete_step(self, message, output_data=None):
            completed["output_data"] = output_data

    def canned(*args, **kwargs):
        return {
            "n_pharmcat_positions": 1226,
            "n_pgx_positions_called": 1175,
            "n_positions_absent": 51,
            "n_positions_uncertain": 0,
            "vcf_path": "/tmp/out.vcf.gz",
            "vcf_size_bytes": 1234,
            "vcf_index": "/tmp/out.vcf.gz.tbi",
            "pharmcat_vcf_path": "/tmp/out.pharmcat.vcf.gz",
            "positions_expressed_in": "GRCh37",
            "symbolic_allele_renamed_from": None,
            "n_symbolic_alleles_renamed": None,
        }

    monkeypatch.setattr(gatk_api, "JobClient", RecordingJobClient)
    monkeypatch.setattr(gatk_api, "convert_gvcf_to_vcf", canned)
    # The endpoint checks hg19 is staged before it hands off to the worker, which is
    # the check that makes a GRCh37 upload fail loudly rather than silently; the worker
    # is stubbed, so the file's contents never matter here.
    hg19 = reference_layout.path("hg19", gatk_api.REFERENCE_DIR)
    hg19.parent.mkdir(parents=True, exist_ok=True)
    hg19.write_bytes(b"")

    body = _post(client, job_id="job-build", source_build="grch37").json()

    assert completed, "complete_step was never called"
    assert completed["output_data"]["positions_expressed_in"] == "GRCh37"
    assert (
        completed["output_data"]["positions_expressed_in"]
        == body["positions_expressed_in"]
    )
    assert completed["output_data"]["n_pgx_positions_called"] == 1175


def test_a_grch38_gvcf_claims_no_projection():
    """None, not "GRCh38": the paragraph's other branch says the positions are
    PharmCAT's own, and a build name here would make it describe a lift that never
    happened."""
    from app.utils.gvcf_provenance import gvcf_provenance_paragraph

    said = gvcf_provenance_paragraph(
        {
            "n_pharmcat_positions": 1226,
            "n_pgx_positions_called": 1223,
            "n_positions_absent": 0,
            "positions_expressed_in": None,
        },
        absent_to_ref=False,
        unspecified_to_ref=False,
    )

    assert "expressed in" not in said
    assert "lifted back" not in said


def test_the_array_conversion_puts_its_counts_on_the_step_row(gatk_api):
    """app/utils/array_provenance.py reads seven names off the array step's row to say
    what the reader's OWN file carried -- as against the vendor-manifest figure the
    upload page quotes, which is an upper bound over every revision of the chip. The
    endpoint called complete_step with a message and no output_data at all, so that
    paragraph could not render and the only coverage number in an array report was the
    manifest's.

    Asserted against the source, because driving this endpoint needs a bcftools that
    writes real records: what matters is that the keys the report reads are the keys
    the step is given.
    """
    source = pathlib.Path(gatk_api.__file__).read_text(encoding="utf-8")
    start = source.index("Array conversion completed")
    block = source[start : start + 1400]

    assert "output_data=" in block, "the array step still reports no output_data"
    for key in (
        "vendor_shape",
        "n_positions_carried",
        "n_pharmcat_positions_rsid",
        "n_no_calls",
        "n_indel_coded",
        "n_unmappable",
        "unmappable_rsids",
    ):
        assert f'"{key}"' in block, f"{key} never reaches the step row"


def test_every_name_the_provenance_modules_read_is_one_a_step_row_carries(gatk_api):
    """The shape of three defects in one release: a fact the sidecar knows, written
    where nothing reads it, and a paragraph that silently never renders. Both
    provenance modules read off the JobStep row and nowhere else, so every name they
    read has to be a name some step is actually given."""
    import re

    source = pathlib.Path(gatk_api.__file__).read_text(encoding="utf-8")
    given = set(re.findall(r'"([a-z_][a-z0-9_]*)":', source)) | set(
        re.findall(r"'([a-z_][a-z0-9_]*)':", source)
    )
    root = pathlib.Path(gatk_api.__file__).resolve().parents[2]

    missing = []
    for module in ("gvcf_provenance.py", "array_provenance.py"):
        text = (root / "app" / "utils" / module).read_text(encoding="utf-8")
        for key in re.findall(
            r"output_data\.get\(\s*[\"']([a-z_][a-z0-9_]*)[\"']", text
        ):
            if key not in given:
                missing.append(f"{module}: {key}")

    assert (
        not missing
    ), "read by a provenance paragraph, never written by gatk-api: " + ", ".join(
        missing
    )


# ---------------------------------------------------------------------------
# A DeepVariant-class gVCF is judged on GQ alone
# ---------------------------------------------------------------------------

# HG003's DPYD c.1627A>G (rs1801159) from DeepVariant 1.10's public WGS gVCF, as the
# PGx pass writes it (GATK 4.7.0.0, threshold 0): DeepVariant's own 0/1, GQ 37, and the
# QUAL GenotypeGVCFs recomputes from DeepVariant's PLs with GATK's prior, 29.64.
_DPYD_C1627 = ("chr1", 97515839, "rs1801159", "T", "C")
_DV_HET = (
    "chr1",
    97515839,
    "T",
    "C",
    "GT:AD:DP:GQ:PL",
    "0/1:19,11:30:37:37,0,56",
    "29.64",
)


def test_a_deepvariant_het_is_kept_on_its_gq(gatk_api, tmp_path):
    called = _called([_DV_HET])
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        called, _positions(tmp_path, [_DPYD_C1627]), min_variant_qual=None
    )
    assert (rewritten, demoted) == (0, 0)
    assert lines == called


def test_the_same_row_from_a_gatk_gvcf_keeps_the_qual_bar(gatk_api, tmp_path):
    """GATK's own gVCFs keep QUAL 30: a HaplotypeCaller het at QUAL 29 is a weak call
    (the panel gVCF's 5-of-34 het had GQ 23 and QUAL 15.6)."""
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([_DV_HET]), _positions(tmp_path, [_DPYD_C1627])
    )
    assert (rewritten, demoted) == (0, 1)
    assert _genotype(_body(lines)[0]) == "./."


def test_a_deepvariant_call_below_gq_20_is_still_a_no_call(gatk_api, tmp_path):
    row = ("chr1", 97515839, "T", "C", "GT:AD:DP:GQ:PL", "0/1:5,2:7:12:12,0,40", "8.0")
    lines, rewritten, demoted = gatk_api.rewrite_homref_to_pharmcat_alleles(
        _called([row]), _positions(tmp_path, [_DPYD_C1627]), min_variant_qual=None
    )
    assert (rewritten, demoted) == (0, 1)


@pytest.mark.parametrize(
    "renamed, expected",
    [(None, 30), ({"renamed": 2, "flavour": "<*>"}, None)],
    ids=["gatk", "deepvariant"],
)
def test_the_endpoint_judges_a_star_gvcf_on_gq_alone(
    client, tools, gatk_api, monkeypatch, renamed, expected
):
    """normalize_staged_gvcf returns its report only for a `<*>` file (None for GATK's
    own), and that is what decides the bar."""
    seen = []
    judge = gatk_api.judge_pgx_pass

    def spy(lines, positions, contested=(), min_variant_qual=30):
        seen.append(min_variant_qual)
        return judge(lines, positions, contested, min_variant_qual)

    monkeypatch.setattr(gatk_api, "judge_pgx_pass", spy)
    monkeypatch.setattr(gatk_api, "normalize_staged_gvcf", lambda *a: renamed)
    _post(client)
    assert seen == [expected]


def test_a_star_gvcfs_variant_pass_runs_at_zero_and_keeps_gq_20(
    client, tools, gatk_api, monkeypatch
):
    """For a DeepVariant-class gVCF GATK's threshold of 30 dropped most of the sample's
    calls -- 1.97 million of DeepVariant's 4.82 million PASS calls kept on HG003, the
    rest absent, which PyPGx reads as reference. At 0 with GQ >= 20 it keeps 4.41
    million, each with DeepVariant's own genotype, and no call DeepVariant did not
    make. A GATK gVCF's variant pass is unchanged (the test above)."""
    monkeypatch.setattr(
        gatk_api, "normalize_staged_gvcf", lambda *a: {"renamed": 2, "flavour": "<*>"}
    )
    resp = _post(client)
    assert resp.status_code == 200, resp.text

    flag = "--standard-min-confidence-threshold-for-calling"
    calls = tools.genotype_calls()
    assert len(calls) == 2, tools.argvs()
    assert all(argv[argv.index(flag) + 1] == "0" for argv in calls), calls
    filters = [a for a in tools.argvs() if a[:3] == ["bcftools", "view", "-e"]]
    assert [f[3] for f in filters] == ['GT="alt" && FMT/GQ<20'], tools.argvs()


# ---------------------------------------------------------------------------
# Contigs the reference does not have
# ---------------------------------------------------------------------------


def test_the_variant_pass_skips_contigs_the_reference_lacks(gatk_api, tmp_path):
    """1000 Genomes' DRAGEN gVCFs carry GRCh38's decoy and HLA contigs; GATK stopped
    on `HLA-A*01:01:38L` 30 minutes into the pass and the run failed."""
    bed, skipped = gatk_api.variant_pass_intervals(
        ["chr1", "chr22", "chrUn_JTFH01000001v1_decoy", "HLA-A*01:01:38L"],
        {"chr1": 248956422, "chr22": 50818468, "chrM": 16569},
        str(tmp_path),
    )
    assert skipped == ["chrUn_JTFH01000001v1_decoy", "HLA-A*01:01:38L"]
    assert Path(bed).read_text() == "chr1\t0\t248956422\nchr22\t0\t50818468\n"


def test_a_gvcf_on_the_references_own_contigs_is_not_restricted(gatk_api, tmp_path):
    assert gatk_api.variant_pass_intervals(
        ["chr1", "chr22"], {"chr1": 1, "chr22": 2, "chrM": 3}, str(tmp_path)
    ) == (None, [])


def test_an_unreadable_reference_index_restricts_nothing(gatk_api, tmp_path):
    assert gatk_api.variant_pass_intervals(["chr1"], {}, str(tmp_path)) == (None, [])


def test_the_endpoint_passes_the_contig_bed_to_the_variant_pass(
    client, tools, gatk_api, monkeypatch, tmp_path
):
    bed = tmp_path / "contigs.bed"
    bed.write_text("chr1\t0\t10\n")
    monkeypatch.setattr(
        gatk_api, "variant_pass_intervals", lambda *a: (str(bed), ["HLA-A*01:01:38L"])
    )
    resp = _post(client)
    assert resp.status_code == 200, resp.text
    (variant_pass,) = [a for a in tools.genotype_calls() if "-XL" in a]
    assert variant_pass[variant_pass.index("-L") + 1] == str(bed)
