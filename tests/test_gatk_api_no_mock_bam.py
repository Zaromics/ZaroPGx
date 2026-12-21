"""The GATK API must never report success over a file it did not produce.

Three conversion endpoints used to save the upload, write a ~21-byte ASCII string
into a `.bam`, and answer `{"success": true}`. `pipelines/pgx/main.nf` copies the
returned path forward, so that placeholder entered the pipeline as if it were a real
alignment and every downstream caller (HLA, PyPGx, GATK) consumed it. BACKLOG 0 /
51 / 112 / 113 / 115.

`docker/gatk-api/gatk_api.py` runs in the `gatk-api` sidecar and is not importable
the way `app.*` is: it reads `/job-client` off `sys.path` and imports `psutil`, which
the dev venv does not ship. The fixture below stubs both and repoints DATA_DIR /
TMPDIR / REFERENCE_DIR at a temp tree, which buys real behavioural coverage of the
handlers -- status codes, the samtools argv, and what is left on disk after a
failure -- rather than a grep over the source. The two source-level assertions that
remain are regression fences around the exact shape of the old defect.
"""

import ast
import gzip
import importlib.util
import logging
import logging.handlers
import math
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
GATK_API_SOURCE = REPO_ROOT / "docker" / "gatk-api" / "gatk_api.py"

# BGZF (and therefore BAM) starts with the gzip magic bytes. Anything else is not a
# BAM, which is precisely what the old placeholder was.
BAM_MAGIC = b"\x1f\x8b"

MINIMAL_BAM = BAM_MAGIC + b"\x08\x04" + b"\x00" * 60


@pytest.fixture(scope="module")
def source():
    return GATK_API_SOURCE.read_text(encoding="utf-8")


def _fake_psutil():
    module = types.ModuleType("psutil")
    module.virtual_memory = lambda: types.SimpleNamespace(total=16 * 1024**3)
    module.Process = lambda *a, **k: types.SimpleNamespace()
    return module


def _fake_job_client():
    """Stand-in for app/utils/job_client.py, which lives at /job-client in the image."""
    module = types.ModuleType("job_client")

    class JobClient:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("no job server in tests")

    module.JobClient = JobClient
    module.create_job_client = lambda *a, **k: JobClient()
    return module


@pytest.fixture(scope="module")
def gatk_api(tmp_path_factory):
    """Import the sidecar module out-of-container, pointed at a temp data tree."""
    root = tmp_path_factory.mktemp("gatk_api_home")
    before_handlers = list(logging.root.handlers)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATA_DIR", str(root / "data"))
        mp.setenv("TMPDIR", str(root / "tmp"))
        mp.setenv("REFERENCE_DIR", str(root / "reference"))
        mp.setitem(sys.modules, "psutil", _fake_psutil())
        mp.setitem(sys.modules, "job_client", _fake_job_client())

        spec = importlib.util.spec_from_file_location(
            "zaropgx_gatk_api_under_test", GATK_API_SOURCE
        )
        module = importlib.util.module_from_spec(spec)
        mp.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        yield module

    # basicConfig() may have attached the module's handlers to the root logger; on
    # Windows an open file handle also blocks temp-dir cleanup.
    for handler in list(logging.root.handlers):
        if handler not in before_handlers:
            logging.root.removeHandler(handler)
    for handler in getattr(module, "_log_handlers", []):
        handler.close()


@pytest.fixture()
def client(gatk_api):
    return TestClient(gatk_api.app)


@pytest.fixture()
def reference_fasta(gatk_api):
    """Materialise the hg38 reference the CRAM path requires."""
    path = Path(gatk_api.REFERENCE_PATHS["hg38"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(">chr1\nACGTACGTACGT\n", encoding="utf-8")
    return path


COORDINATE_HEADER = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:12\n"
UNSORTED_HEADER = b"@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:chr1\tLN:12\n"
QUERYNAME_HEADER = b"@HD\tVN:1.6\tSO:queryname\n@SQ\tSN:chr1\tLN:12\n"
HEADER_WITHOUT_SO = b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:12\n"


class FakeSamtools:
    """Enough of samtools to drive the handlers, recording every argv.

    Defaults to reporting a coordinate-sorted input, which is the common case;
    tests that care set `.header` before posting.
    """

    def __init__(self):
        self.header = COORDINATE_HEADER
        self.calls = []
        # subcommand -> (returncode, stderr). Note "view" covers the header probe too.
        self.fail = {}
        # idxstats rows: (name, length, mapped, unmapped)
        self.idxstats = [("chr1", 12, 100, 3), ("*", 0, 0, 7)]
        # stderr returned by the conversion even when it exits 0
        self.conversion_stderr = b""

    def argvs(self):
        return [
            list(c["cmd"]) for c in self.calls if isinstance(c["cmd"], (list, tuple))
        ]

    def ran(self, *prefix):
        """Every recorded argv starting with `prefix`."""
        want = list(prefix)
        return [argv for argv in self.argvs() if argv[: len(want)] == want]

    def run(self, cmd, *args, **kwargs):
        argv = list(cmd) if isinstance(cmd, (list, tuple)) else str(cmd).split()
        record = {"cmd": cmd, "kwargs": kwargs, "input_bytes": None}
        self.calls.append(record)

        def done(returncode, stdout=b"", stderr=b""):
            # detect_reference() passes text=True; the conversion helpers do not.
            # Getting this wrong makes the caller's `str in bytes` blow up and the
            # detection silently return nothing, which is how a real mismatch would
            # slip through unnoticed.
            if kwargs.get("text"):
                stdout = stdout.decode("utf-8") if isinstance(stdout, bytes) else stdout
                stderr = stderr.decode("utf-8") if isinstance(stderr, bytes) else stderr
            return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

        subcommand = argv[1] if len(argv) > 1 else ""
        if subcommand in self.fail:
            code, stderr = self.fail[subcommand]
            return done(code, stderr=stderr)

        # `samtools view -H` -- header read, no output file
        if argv[:3] == ["samtools", "view", "-H"]:
            return done(0, stdout=self.header)

        # `samtools index <bam>` -- writes the .bai beside it.
        # Only ever for an absolute path: when a mutation run reverts a sink to a
        # shell string, str(cmd).split() yields a relative fragment and this would
        # otherwise drop a junk file in the repo root.
        if argv[:2] == ["samtools", "index"]:
            if os.path.isabs(argv[-1]):
                Path(f"{argv[-1]}.bai").write_bytes(b"BAI\x01")
            return done(0)

        # `samtools idxstats <bam>` -- record counts, read from the index
        if argv[:2] == ["samtools", "idxstats"]:
            rows = "".join(
                f"{name}\t{length}\t{mapped}\t{unmapped}\n"
                for name, length, mapped, unmapped in self.idxstats
            )
            return done(0, stdout=rows.encode("utf-8"))

        # A conversion: snapshot the input now, the work dir is deleted afterwards.
        if argv[:2] in (["samtools", "view"], ["samtools", "sort"]):
            record["input_bytes"] = Path(argv[-1]).read_bytes()

        if "-o" in argv:
            Path(argv[argv.index("-o") + 1]).write_bytes(MINIMAL_BAM)
            return done(0, stderr=self.conversion_stderr)
        return done(0)


@pytest.fixture()
def samtools(gatk_api, monkeypatch):
    fake = FakeSamtools()
    monkeypatch.setattr(gatk_api.subprocess, "run", fake.run)
    return fake


def _bam_files(gatk_api):
    """Every .bam anywhere the service can write -- scratch and shared volume both."""
    found = []
    for root in (gatk_api.TEMP_DIR, gatk_api.DATA_DIR):
        found.extend(Path(root).rglob("*.bam"))
    return sorted(found)


def _conversion_argv(samtools):
    """The one recorded call that converted the input -- `view -b` or `sort`.

    Excludes the `view -H` header probe, which is a read, not a conversion.
    """
    matches = [
        argv
        for argv in samtools.argvs()
        if argv[:2] == ["samtools", "sort"]
        or (argv[:2] == ["samtools", "view"] and "-H" not in argv)
    ]
    assert len(matches) == 1, f"expected one conversion call, got {matches}"
    return matches[0]


# --------------------------------------------------------------------------
# Regression fences on the exact shape of the old defect
# --------------------------------------------------------------------------


def test_no_mock_bam_payload_literal_survives(source):
    offenders = [
        f"{n}: {line.strip()}"
        for n, line in enumerate(source.splitlines(), 1)
        if re.search(r"mock\s*bam", line, re.IGNORECASE)
    ]
    assert offenders == [], "placeholder BAM payload still present:\n" + "\n".join(
        offenders
    )


def test_module_never_writes_a_literal_payload_to_a_file(source):
    """No output may be conjured from a literal. Only samtools writes alignments.

    Renaming the placeholder string would slip past the assertion above. Matching on
    the *write* rather than on the variable name means `open(out_path, "wb")` cannot
    slip past either: the only way to fabricate a file is to write bytes at it, and
    every legitimate write in this module comes from an upload or from json.dumps.
    """
    offenders = re.findall(r"\.write\(\s*b[\"'][^\"']", source)
    assert offenders == [], f"literal bytes written to a file: {offenders}"

    handwritten = re.findall(
        r"open\(\s*(\w*bam\w*)\s*,\s*[\"']wb[\"']", source, re.IGNORECASE
    )
    assert handwritten == [], f"BAM opened for writing outside samtools: {handwritten}"


def test_no_endpoint_advertises_a_mock_implementation(source):
    assert "mock implementation" not in source.lower()


# --------------------------------------------------------------------------
# /align-fastq: align for real, or refuse -- never fabricate
# --------------------------------------------------------------------------


FASTQ_BYTES = b"@r1\nACGT\n+\nIIII\n"
ILLUMINA_FASTQ = b"".join(
    b"@A00123:45:HXXXXDSXX:1:1101:%d:%d\n%s\n+\n%s\n"
    % (1000 + i, 2000 + i, b"A" * 100, b"I" * 100)
    for i in range(30)
)


def test_align_fastq_refuses_when_the_reference_is_absent(client):
    """The endpoint is implemented now, but its reference is a host-side bind mount
    rather than part of the image, so an unprepared deployment must be told that
    plainly instead of being handed a fabricated BAM."""
    resp = client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", ILLUMINA_FASTQ, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert "build-align-index.sh" in detail, "the refusal must name the way out"


def test_the_refusal_names_a_reference_kept_under_its_old_name(
    client, gatk_api, tmp_path, monkeypatch
):
    """A folder of its own (ZAROPGX_ALIGN_REFERENCE) is out of the genome downloader's
    reach, so after 0.4.8 it still holds pypgx_grch38.fasta. The index is there: the
    refusal says so, and that the script renames it rather than rebuilding it."""
    folder = tmp_path / "align"
    folder.mkdir()
    (folder / "pypgx_grch38.fasta").write_text(">chr1\nA\n")
    monkeypatch.setattr(
        gatk_api, "ALIGN_REFERENCE_FASTA", str(folder / "grch38_align.fasta")
    )
    resp = client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", ILLUMINA_FASTQ, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert "pypgx_grch38.fasta" in detail and "renames it" in detail


def test_align_fastq_leaves_no_bam_behind(client, gatk_api, reference_fasta):
    """The original defect: a ~21-byte ASCII placeholder written into a `.bam` and
    reported as success. Takes `reference_fasta` deliberately, so the test cannot
    pass purely because an earlier check short-circuited."""
    before = _bam_files(gatk_api)
    client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", ILLUMINA_FASTQ, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert _bam_files(gatk_api) == before


def test_align_fastq_refuses_a_non_grch38_target(client):
    resp = client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", ILLUMINA_FASTQ, "text/plain")},
        data={"reference_genome": "hg19"},
    )
    assert resp.status_code == 400, resp.text
    assert "GRCh38" in resp.json()["detail"]


def test_align_fastq_refuses_an_undetectable_platform(
    client, gatk_api, monkeypatch, tmp_path
):
    """`@r1` carries no instrument structure, so PL: cannot be established.

    Reached only once the reference checks pass, hence the stubbed paths: the point
    is that an unknown platform is refused rather than defaulted to ILLUMINA, which
    would write an unverified claim about the sample into every result downstream.
    """
    fasta = tmp_path / "ref.fasta"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    image = tmp_path / "ref.fasta.img"
    image.write_bytes(b"not-a-real-index")
    monkeypatch.setattr(gatk_api, "ALIGN_REFERENCE_FASTA", str(fasta))
    monkeypatch.setattr(gatk_api, "ALIGN_INDEX_IMAGE", str(image))
    for suffix in gatk_api.ALIGN_BWA_INDEX_SUFFIXES:
        Path(str(fasta) + suffix).write_bytes(b"not-a-real-index")

    resp = client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", FASTQ_BYTES, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "platform" in detail.lower()
    assert "align the reads yourself" in detail


def test_align_fastq_no_longer_claims_the_image_ships_no_aligner(gatk_api):
    """The 501 this route used to return gave a false reason.

    GATK has bundled bwa-mem as a JNI native (`libbwa.Linux.so`, inside the fat jar)
    since GATK 4, so an aligner was in this image the whole time and only the
    endpoint was missing. A false reason is worse than a blunt one here: it sent
    people away to align a file the stack could already align.
    """
    source = Path(gatk_api.__file__).read_text(encoding="utf-8")
    assert "ships no aligner" not in source
    assert "FASTQ alignment is not implemented" not in source
    # And it really does use GATK's own bwa rather than a second one.
    assert "BwaSpark" in source


def test_align_fastq_records_the_reason_on_the_job(gatk_api, client, monkeypatch):
    """A caller that gets refused is mid-run, so the reason must reach the job
    rather than surfacing as a bare Nextflow exit status."""
    failures = []

    class RecordingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def start_step(self, *args, **kwargs):
            return None

        async def log_progress(self, *args, **kwargs):
            return None

        async def fail_step(self, message, *args, **kwargs):
            failures.append(message)

        async def complete_step(self, *args, **kwargs):
            return None

    monkeypatch.setattr(gatk_api, "JobClient", RecordingClient)

    resp = client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", ILLUMINA_FASTQ, "text/plain")},
        data={"reference_genome": "hg38", "job_id": "job-77"},
    )
    assert resp.status_code == 503
    assert failures, "the refusal must be recorded on the job"
    assert "alignment" in " ".join(failures).lower()


def test_align_fastq_refusal_survives_a_dead_job_server(gatk_api, client, monkeypatch):
    """Best-effort reporting must not turn the refusal into something else."""

    class DeadClient:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("job server unreachable")

    monkeypatch.setattr(gatk_api, "JobClient", DeadClient)

    resp = client.post(
        "/align-fastq",
        files={"file": ("sample.fastq", ILLUMINA_FASTQ, "text/plain")},
        data={"reference_genome": "hg38", "job_id": "job-77"},
    )
    assert resp.status_code == 503


# --------------------------------------------------------------------------
# /cram-to-bam
# --------------------------------------------------------------------------


def test_cram_to_bam_shells_out_to_samtools_view(
    client, gatk_api, reference_fasta, samtools
):
    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text

    argv = _conversion_argv(samtools)
    assert argv[:3] == ["samtools", "view", "-b"]
    # CRAM is reference-compressed: -T is not optional.
    assert "-T" in argv
    assert argv[argv.index("-T") + 1] == str(reference_fasta)

    body = resp.json()
    assert body["success"] is True
    out = Path(body["bam_path"])
    assert argv[argv.index("-o") + 1] == str(out)
    assert out.read_bytes()[:2] == BAM_MAGIC


def test_upload_reaches_samtools_byte_for_byte(
    client, gatk_api, reference_fasta, samtools, monkeypatch
):
    """The upload is streamed to disk in chunks; it must arrive intact.

    The chunk size is shrunk so the copy loop really iterates -- at the production
    8 MiB a test payload would fit in a single read and a non-chunked implementation
    would pass.
    """
    monkeypatch.setattr(gatk_api, "UPLOAD_CHUNK_BYTES", 4096)
    payload = b"CRAM\x03\x00" + bytes(range(256)) * 512
    assert len(payload) > 4096 * 8, "payload must span many chunks"

    client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", payload, "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    call = [c for c in samtools.calls if c["input_bytes"] is not None][0]
    assert call["input_bytes"] == payload


def test_uploaded_filename_cannot_escape_the_work_directory(
    client, gatk_api, reference_fasta, samtools
):
    """A crafted multipart filename must not steer where anything is written."""
    client.post(
        "/cram-to-bam",
        files={
            "file": (
                "../../../../etc/evil.cram",
                b"CRAM\x03\x00",
                "application/octet-stream",
            )
        },
        data={"reference_genome": "hg38"},
    )

    argv = _conversion_argv(samtools)
    scratch = Path(gatk_api.TEMP_DIR).resolve()
    results = (Path(gatk_api.DATA_DIR) / "results").resolve()
    assert scratch in Path(argv[-1]).resolve().parents
    assert results in Path(argv[argv.index("-o") + 1]).resolve().parents


def test_returned_bam_lives_on_the_shared_volume_not_container_private_tmp(
    client, gatk_api, reference_fasta, samtools
):
    """The caller resolves bam_path from another container.

    Nextflow processes run inside the nextflow container (`process.executor = 'local'`,
    no `container:` directive) and do `cp "$BAM_PATH" .`. The only filesystem both it
    and gatk-api mount is ./data. A path under TMPDIR=/tmp/gatk_temp is on this
    container's private layer, so returning one is success over an unreadable file.
    """
    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text

    bam_path = Path(resp.json()["bam_path"]).resolve()
    data_dir = Path(gatk_api.DATA_DIR).resolve()
    assert data_dir in bam_path.parents, f"{bam_path} is not under DATA_DIR"
    assert Path(gatk_api.TEMP_DIR).resolve() not in bam_path.parents
    assert bam_path.exists()


def test_output_is_scoped_to_the_job_id_the_cleanup_service_reaps(
    client, gatk_api, reference_fasta, samtools
):
    """app/services/cleanup_service.py removes /data/results/{job_id}."""
    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38", "job_id": "job-4242"},
    )
    assert resp.status_code == 200, resp.text

    scope = (Path(gatk_api.DATA_DIR) / "results" / "job-4242").resolve()
    assert scope in Path(resp.json()["bam_path"]).resolve().parents


def test_job_id_cannot_traverse_out_of_the_results_tree(
    client, gatk_api, reference_fasta, samtools
):
    """job_id is a multipart form field, so it cannot be path-joined unchecked."""
    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38", "job_id": "../../../../etc/pwned"},
    )
    assert resp.status_code == 200, resp.text

    results = (Path(gatk_api.DATA_DIR) / "results").resolve()
    assert results in Path(resp.json()["bam_path"]).resolve().parents


def test_scratch_directory_is_not_left_behind(
    client, gatk_api, reference_fasta, samtools
):
    """A WGS input is full size; nothing used to delete it, on success or failure."""
    before = sorted(Path(gatk_api.TEMP_DIR).iterdir())

    client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )
    assert sorted(Path(gatk_api.TEMP_DIR).iterdir()) == before

    client.post(
        "/sam-to-bam",
        files={"file": ("sample.sam", SAM_BODY, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert sorted(Path(gatk_api.TEMP_DIR).iterdir()) == before


def test_failed_conversion_leaves_nothing_on_the_shared_volume(
    client, gatk_api, reference_fasta, monkeypatch
):
    results = Path(gatk_api.DATA_DIR) / "results"
    results.mkdir(parents=True, exist_ok=True)
    before = sorted(p.name for p in results.iterdir())

    monkeypatch.setattr(
        gatk_api.subprocess,
        "run",
        lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 1, b"", b"boom"),
    )
    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    assert resp.status_code == 500
    assert sorted(p.name for p in results.iterdir()) == before
    assert sorted(Path(gatk_api.TEMP_DIR).iterdir()) == []


def test_output_is_verified_with_samtools_quickcheck(
    client, gatk_api, reference_fasta, samtools
):
    """Magic bytes only prove BGZF framing; a bgzipped VCF would pass that."""
    client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    quickchecks = samtools.ran("samtools", "quickcheck")
    assert len(quickchecks) == 1, f"expected one quickcheck, got {quickchecks}"


def test_quickcheck_rejection_is_not_reported_as_success(
    client, gatk_api, reference_fasta, samtools
):
    """A truncated BAM has valid magic bytes and a missing EOF block."""
    samtools.fail["quickcheck"] = (1, b"EOF marker absent")
    before = _bam_files(gatk_api)

    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    assert resp.status_code == 500, resp.text
    assert resp.json().get("success") is not True
    assert "quickcheck" in resp.json()["detail"]
    assert _bam_files(gatk_api) == before


# --------------------------------------------------------------------------
# Command injection via the uploaded filename
#
# `file.filename` arrives in the multipart body and nothing upstream of this
# service sanitises it. On main it was joined straight into a temp path that then
# reached three separate `shell=True` call sites from /variant-call. gatk-api has
# no authentication and is reachable from the Docker host (127.0.0.1:5002) and from
# any container on the compose network, so this was live inside the trust boundary.
# (app/main.py's route used to apply werkzeug secure_filename, which was weaker
# still -- it returns "" for "..." -- and now carries a copy of safe_upload_name;
# see tests/test_upload_name_sanitiser.py.)
#
# Both halves are pinned here: the filename is neutralised at the source, and each
# sink takes argv so the class stays closed whatever a future caller passes.
# --------------------------------------------------------------------------

PAYLOAD_FILENAME = "x;touch /tmp/pwned;.bam"
SHELL_METACHARACTERS = ";|&$`><\n"


def test_safe_upload_name_neutralises_the_payload(gatk_api):
    stored = gatk_api.safe_upload_name(PAYLOAD_FILENAME, "job-uuid")

    for char in SHELL_METACHARACTERS + "/\\ ":
        assert char not in stored, f"{char!r} survived into {stored!r}"
    # The extension still drives the endpoint's format branching.
    assert stored.endswith(".bam")
    # basename() already reduces this payload to "pwned;.bam" (it contains a "/"),
    # and the allowlist then drops the ";". Every byte left is ours or [A-Za-z0-9_-].
    assert stored == "pwned_job-uuid.bam"


@pytest.mark.parametrize(
    "hostile",
    [
        "x;touch /tmp/pwned;.bam",
        "$(id).bam",
        "`id`.cram",
        "a|nc evil 1234.sam",
        "../../../../etc/passwd.bam",
        "sample name with spaces.bam",
        "",
        None,
    ],
)
def test_safe_upload_name_output_is_always_inert(gatk_api, hostile):
    stored = gatk_api.safe_upload_name(hostile, "abc123")
    assert re.fullmatch(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9.]+)?", stored), stored
    assert os.sep not in stored and "/" not in stored


def test_extension_is_preserved_so_format_branching_still_works(gatk_api):
    for name, expected in [
        ("s.bam", ".bam"),
        ("s.CRAM", ".cram"),
        ("s.sam", ".sam"),
        ("s.vcf", ".vcf"),
        ("s.vcf.gz", ".vcf.gz"),
        ("s.unknown", ""),
    ]:
        assert gatk_api.safe_upload_name(name, "u").endswith(expected)


# --------------------------------------------------------------------------
# ...and the branching has to be able to read the extension back
#
# safe_upload_name preserves `.vcf.gz` deliberately -- SAFE_UPLOAD_EXTENSIONS
# is ordered longest-first precisely so it wins over `.gz`. But every consumer
# read it back with `os.path.splitext(name)[1]`, which returns only the *final*
# component. So `file_ext` was `.gz`, and the comparisons written against
# `'.vcf.gz'` could never be true: a bgzipped VCF skipped reference
# auto-detection, missed both format branches, and was answered
# `400 Unsupported file format: .gz`. stored_extension()/stored_stem() match
# against the same tuple the sanitiser chose from, so the two halves cannot
# disagree.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("sample_job.vcf.gz", ".vcf.gz"),
        ("sample_job.VCF.GZ", ".vcf.gz"),
        ("sample_job.vcf", ".vcf"),
        ("sample_job.bam", ".bam"),
        ("sample_job.cram", ".cram"),
        ("sample_job.sam", ".sam"),
        ("sample_job.bcf", ".bcf"),
        ("sample_job.fastq", ".fastq"),
        ("sample_job.fq", ".fq"),
        # The compressed FASTQ forms, which the allowlist did not carry until
        # now: `stored_extension` must read back the whole two-part suffix, not
        # the `.gz` os.path.splitext would return.
        ("sample_job.fastq.gz", ".fastq.gz"),
        ("sample_job.fq.gz", ".fq.gz"),
        ("sample_job.FASTQ.GZ", ".fastq.gz"),
        ("sample_job", ""),
        ("upload_job.unknown", ""),
    ],
)
def test_stored_extension_reads_back_what_the_sanitiser_preserved(
    gatk_api, name, expected
):
    assert gatk_api.stored_extension(name) == expected


@pytest.mark.parametrize("name", ["sample_job.fastq.gz", "sample_job.fq.gz"])
def test_stored_stem_strips_the_whole_compressed_fastq_suffix(gatk_api, name):
    """A stem with `.fastq` still on it derives `<name>.fastq.bam` downstream."""
    assert gatk_api.stored_stem(name) == "sample_job"


def test_stored_extension_differs_from_splitext_exactly_where_the_bug_was(gatk_api):
    """The contrast, stated outright so the next reader does not re-derive it."""
    assert os.path.splitext("sample_job.vcf.gz")[1] == ".gz"
    assert gatk_api.stored_extension("sample_job.vcf.gz") == ".vcf.gz"
    # Which is what made the dead comparison dead.
    assert os.path.splitext("sample_job.vcf.gz")[1].lower() != ".vcf.gz"


def test_every_preserved_extension_is_recognised_again(gatk_api):
    """No suffix may be preservable by one half and unreadable by the other."""
    for extension in gatk_api.SAFE_UPLOAD_EXTENSIONS:
        stored = gatk_api.safe_upload_name(f"sample{extension}", "job-uuid")
        assert gatk_api.stored_extension(stored) == extension


@pytest.mark.parametrize(
    "name,expected",
    [
        ("sample_job.vcf.gz", "sample_job"),
        ("sample_job.vcf", "sample_job"),
        ("sample_job.bam", "sample_job"),
        ("sample_job", "sample_job"),
    ],
)
def test_stored_stem_strips_the_whole_suffix(gatk_api, name, expected):
    """`splitext(...)[0]` left the `.vcf` on, deriving `<name>.vcf.vcf`."""
    assert gatk_api.stored_stem(name) == expected


def test_bgzipped_vcf_is_accepted_instead_of_rejected_as_unsupported(
    client, gatk_api, reference_fasta
):
    """The live consequence: /variant-call used to 400 on a legitimate .vcf.gz."""
    resp = client.post(
        "/variant-call",
        files={
            "file": ("sample.vcf.gz", b"\x1f\x8b\x08\x04rubbish", "application/gzip")
        },
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    assert "Unsupported file format" not in resp.text
    body = resp.json()
    assert body["status"] == gatk_api.JOB_STATUS_COMPLETED
    # It is returned as an already-called VCF, not sent to HaplotypeCaller.
    assert body["output_file"].endswith(".vcf.gz")


def test_no_stored_name_is_split_with_splitext(source):
    """Regression fence on the exact defective expression, at every site.

    `filename` is always safe_upload_name()'s output and `file_path` is always a
    path built from one, so either may carry a two-part extension;
    `os.path.splitext` cannot see that. Both names are fenced: an earlier cut of
    this test checked only `filename` and so passed while detect_reference() was
    still splitting `file_path` the old way, leaving its `.vcf.gz` branch dead.

    Not fenced, and correctly so: splitext on a *reference* path (`fasta_path`,
    the `.dict` sidecar derivation) -- those are single-extension files this
    module names itself, not uploads.
    """
    offenders = [
        (i, line.strip())
        for i, line in enumerate(source.splitlines(), 1)
        if "os.path.splitext(filename)" in line or "os.path.splitext(file_path)" in line
    ]
    assert not offenders, (
        f"gatk_api.py splits a stored upload name with os.path.splitext at "
        f"{offenders}; use stored_extension()/stored_stem()"
    )


def test_detect_reference_reads_a_bgzipped_vcf_header(gatk_api, tmp_path):
    """The branch that named '.vcf.gz' but could never run for one.

    Two defects stacked: splitext reported `.gz` so the branch was unreachable,
    and the branch opened the file as plain text, which cannot read bgzip even
    once it is reachable.
    """
    path = tmp_path / "sample_job.vcf.gz"
    with gzip.open(path, "wt") as handle:
        handle.write("##fileformat=VCFv4.2\n##reference=GRCh37/hg19\n#CHROM\tPOS\n")

    assert gatk_api.detect_reference(str(path), default_reference="hg38") == "hg19"


def test_detect_reference_does_not_guess_from_compressed_bytes(gatk_api, tmp_path):
    """A false positive here silently *overrides* the caller's reference_genome.

    The plain-text 10 KiB scan matches three-character tokens ('b38', 'b37'), so
    over deflate output it is a coin-flip generator, not a detector. Routing
    .vcf.gz into detect_reference() at all is new, so this is the failure mode
    that change could have introduced. The bgzipped body below decompresses to a
    header with no reference field; the caller's default must survive.
    """
    path = tmp_path / "sample_job.vcf.gz"
    with gzip.open(path, "wt") as handle:
        handle.write("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\n")

    assert gatk_api.detect_reference(str(path), default_reference="hg38") == "hg38"

    # And the scan really is skipped rather than merely failing to match: a
    # compressed payload whose *raw* bytes spell b37 must not be believed.
    raw = tmp_path / "planted_job.vcf.gz"
    raw.write_bytes(b"b37" + b"\x00" * 64)
    assert gatk_api.detect_reference(str(raw), default_reference="hg38") == "hg38"


# --------------------------------------------------------------------------
# BAM and CRAM are compressed, and they are the main path
#
# The raw 10 KiB token scan was guarded for `.vcf.gz` and left running over
# `.bam` and `.cram` -- BGZF in both cases, i.e. deflate output, where `b38` and
# `b37` are three-byte substrings that turn up by chance roughly once in a few
# hundred files. A hit *overrode* the caller's reference_genome, so the sample
# was then analysed against the wrong assembly: wrong coordinates, wrong calls,
# and nothing in the output saying so.
#
# The header is the evidence. `@SQ SN/LN` states the coordinate system every
# record in the file is expressed in; a substring of compressed bytes states
# nothing.
# --------------------------------------------------------------------------

GRCH38_SQ = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"
# GRCh37 under each of its two naming conventions. They are not interchangeable:
# `chr1` is ucsc.hg19.fasta and `1` is human_g1k_v37.fasta, two different files.
HG19_SQ = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n"
B37_SQ = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:249250621\n"


@pytest.mark.parametrize("extension", [".bam", ".cram"])
def test_planted_tokens_in_compressed_bytes_are_not_believed(
    gatk_api, samtools, tmp_path, extension
):
    """The live false positive, stated as its consequence.

    The body spells `b37` in its raw bytes; the header says GRCh38. Believing
    the bytes here means calling an hg38 sample against hg19 coordinates.
    """
    samtools.header = GRCH38_SQ
    path = tmp_path / f"sample_job{extension}"
    path.write_bytes(b"\x1f\x8b" + b"b37" * 64 + b"\x00" * 16)

    assert gatk_api.detect_reference(str(path), default_reference=None) == "hg38"


@pytest.mark.parametrize("extension", [".bam", ".cram"])
def test_an_unreadable_alignment_is_never_guessed_at_from_its_bytes(
    gatk_api, samtools, tmp_path, extension
):
    """samtools could not read the header, so there is no evidence at all.

    There must be no raw-bytes second opinion for these formats: the caller's
    own choice survives instead of being replaced by a coin flip.
    """
    samtools.fail = {"view": (1, b"[E::hts_open] fail")}
    path = tmp_path / f"sample_job{extension}"
    path.write_bytes(b"\x1f\x8b" + b"b38" * 64)

    assert gatk_api.detect_reference(str(path), default_reference="hg19") == "hg19"


@pytest.mark.parametrize(
    "header,expected",
    [
        # SN before LN, LN before SN, and an M5 wedged between them: SAM tags are
        # unordered, and the old literal `"SN:chr1\tLN:248956422"` match read all
        # but the first as undetectable.
        (b"@SQ\tSN:chr1\tLN:248956422\n", "hg38"),
        (b"@SQ\tLN:248956422\tSN:chr1\n", "hg38"),
        (
            b"@SQ\tSN:chr1\tM5:6aef897c3d6ff0c78aff06ac189178dd\tLN:248956422\n",
            "hg38",
        ),
        # GRCh37 ships twice, under two naming conventions and as two different
        # FASTAs, so the SN prefix decides *which reference file* the answer
        # names -- not merely which assembly. `1` is b37 (human_g1k_v37.fasta),
        # `chr1` is UCSC (ucsc.hg19.fasta). Answering "GRCh37" and discarding the
        # prefix would leave the caller a 50/50 guess on the one axis that
        # decides whether the alignment can run at all.
        (b"@SQ\tSN:1\tLN:249250621\n", "grch37"),
        (b"@SQ\tSN:chr1\tLN:249250621\n", "hg19"),
        # A build is identifiable from chromosomes other than the first, and the
        # prefix rule holds there too.
        (b"@SQ\tSN:chrX\tLN:156040895\n", "hg38"),
        (b"@SQ\tSN:chrX\tLN:155270560\n", "hg19"),
        (b"@SQ\tSN:X\tLN:155270560\n", "grch37"),
        (b"@SQ\tSN:chr2\tLN:242193529\n", "hg38"),
        (b"@SQ\tSN:2\tLN:243199373\n", "grch37"),
        # GRCh38 ships once -- REFERENCE_PATHS['grch38'] is the same path string
        # as REFERENCE_PATHS['hg38'] -- so there is no un-prefixed GRCh38 FASTA
        # to name and both conventions answer hg38.
        (b"@SQ\tSN:1\tLN:248956422\n", "hg38"),
    ],
)
def test_the_sq_records_are_read_field_wise(
    gatk_api, samtools, tmp_path, header, expected
):
    samtools.header = b"@HD\tVN:1.6\tSO:coordinate\n" + header
    path = tmp_path / "sample_job.bam"
    path.write_bytes(b"\x1f\x8b")

    assert gatk_api.detect_reference(str(path), default_reference=None) == expected


def test_every_detected_name_is_one_this_service_can_resolve(gatk_api):
    """Detection's answers feed REFERENCE_PATHS directly, so they must be keys.

    A detected name that is not in REFERENCE_PATHS reaches the validation gate
    below it and 400s the job -- so the two tables have to agree.
    """
    for key in gatk_api.ASSEMBLY_REFERENCE_KEYS.values():
        assert key in gatk_api.REFERENCE_PATHS, key
        assert key in gatk_api.REFERENCE_BUILDS, key


def test_the_two_grch37_references_are_genuinely_different_files(gatk_api):
    """The premise the prefix rule rests on, stated so it cannot rot.

    If these ever became the same path, the hg19/grch37 distinction would be
    pointless churn -- which is exactly what hg38/grch38 already are.
    """
    assert (
        gatk_api.REFERENCE_PATHS["hg19"] != gatk_api.REFERENCE_PATHS["grch37"]
    ), "hg19 and grch37 now name one file; the prefix rule can be dropped"
    assert (
        gatk_api.REFERENCE_PATHS["hg38"] == gatk_api.REFERENCE_PATHS["grch38"]
    ), "grch38 is no longer a symlink to hg38; hg38 needs a prefix rule too"


def test_a_header_naming_two_assemblies_is_undetectable(gatk_api, samtools, tmp_path):
    """Neither answer describes this file, so there is no answer to give."""
    samtools.header = (
        b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n@SQ\tSN:chr2\tLN:243199373\n"
    )
    path = tmp_path / "sample_job.bam"
    path.write_bytes(b"\x1f\x8b")

    assert gatk_api.detect_reference(str(path), default_reference=None) is None


def test_one_assembly_under_two_naming_conventions_is_undetectable(
    gatk_api, samtools, tmp_path
):
    """A mixed-naming header names no single FASTA, so it gets no answer.

    Both records really are GRCh37, so an assembly-level check would happily
    answer -- and then pick one of two incompatible references at random.
    """
    samtools.header = (
        b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:249250621\n@SQ\tSN:2\tLN:243199373\n"
    )
    path = tmp_path / "sample_job.bam"
    path.write_bytes(b"\x1f\x8b")

    assert gatk_api.detect_reference(str(path), default_reference=None) is None


def test_the_sam_format_version_is_not_a_reference_build(gatk_api, samtools, tmp_path):
    """`@HD VN:` is the SAM spec version, never an assembly.

    The old code ran `"38" in ref_version` / `"19" in ref_version` over it, which
    is a category error waiting for a `VN:1.38` to make it a live one.
    """
    samtools.header = b"@HD\tVN:1.38\tSO:coordinate\n@SQ\tSN:ctg1\tLN:1234\n"
    path = tmp_path / "sample_job.bam"
    path.write_bytes(b"\x1f\x8b")

    assert gatk_api.detect_reference(str(path), default_reference=None) is None


def test_the_pg_reference_path_is_only_consulted_when_the_sq_records_are_silent(
    gatk_api, samtools, tmp_path
):
    """A recorded command line describes the tool run, not these records."""
    path = tmp_path / "sample_job.bam"
    path.write_bytes(b"\x1f\x8b")

    # @SQ silent -> the @PG path is the only evidence there is. `-R <fasta>` is
    # GATK's reference flag, so this is a GATK @PG line.
    samtools.header = (
        b"@SQ\tSN:ctg1\tLN:1234\n"
        b"@PG\tID:GATK\tCL:HaplotypeCaller -R /ref/hg19/ucsc.hg19.fasta -I in.bam\n"
    )
    assert gatk_api.detect_reference(str(path), default_reference=None) == "hg19"

    # @SQ speaks -> it wins, even against a contradicting @PG line, because the
    # records were lifted over after that command ran.
    samtools.header = (
        b"@SQ\tSN:chr1\tLN:248956422\n"
        b"@PG\tID:GATK\tCL:HaplotypeCaller -R /ref/hg19/ucsc.hg19.fasta -I in.bam\n"
    )
    assert gatk_api.detect_reference(str(path), default_reference=None) == "hg38"


def test_a_bwa_read_group_is_not_mistaken_for_a_reference(gatk_api, samtools, tmp_path):
    """`-R` is GATK's reference flag but *bwa mem's read-group* flag.

    In a bwa @PG line the token after -R is an @RG string, and a sample or
    library name is free to contain 'hg19'. Reading that as the assembly would
    reinstate exactly the kind of substring guess this change removed -- and its
    answer feeds an override of the caller's reference.
    """
    path = tmp_path / "sample_job.bam"
    path.write_bytes(b"\x1f\x8b")
    samtools.header = (
        b"@SQ\tSN:ctg1\tLN:1234\n"
        b"@PG\tID:bwa\tCL:bwa mem -R @RG\\tID:1\\tSM:patient_hg19\\tLB:lib1 ref.fa in.fq\n"
    )

    assert gatk_api.detect_reference(str(path), default_reference=None) is None


def test_looks_like_text_rejects_container_bytes(gatk_api):
    """The guard that keeps the last-resort scan off compressed formats."""
    assert gatk_api.looks_like_text(b"##fileformat=VCFv4.2\n")
    assert not gatk_api.looks_like_text(b"\x1f\x8b\x08\x04\x00\x00b37")
    assert not gatk_api.looks_like_text(b"b37\x00\x00")
    assert not gatk_api.looks_like_text(b"\xff\xfe\xfdb38")
    assert not gatk_api.looks_like_text(b"")


def test_looks_like_text_tolerates_a_character_split_by_the_read(gatk_api):
    """The buffer is a fixed-size read off the front of a file, so its last
    character may be half-present. That is an artefact of the read, not evidence
    of a container, and rejecting it would silently skip the scan for any UTF-8
    text file whose 10240th byte landed mid-character."""
    truncated = ("x" * 10239 + "é").encode("utf-8")[:10240]
    assert truncated[-1:] == b"\xc3", "the fixture is not actually cut mid-character"

    assert gatk_api.looks_like_text(truncated)
    # A genuinely undecodable buffer is still rejected -- the tolerance is three
    # trailing bytes, not a licence to ignore errors anywhere in the blob.
    assert not gatk_api.looks_like_text(b"\xff\xfe\xfd" + b"x" * 100)


def test_a_compressed_format_with_no_structured_reader_is_not_scanned(
    gatk_api, tmp_path
):
    """`.bcf` is BGZF too, and it has no header reader here."""
    path = tmp_path / "sample_job.bcf"
    path.write_bytes(b"BCF\x02\x02" + b"\x00" * 8 + b"b37" * 32)

    assert gatk_api.detect_reference(str(path), default_reference="hg38") == "hg38"


def test_a_genuinely_textual_file_is_still_scanned(gatk_api, tmp_path):
    """The last resort still works where it is meaningful: real text."""
    path = tmp_path / "sample_job.unknown"
    path.write_text("some header\nreference: GRCh37/hg19\n", encoding="utf-8")

    assert gatk_api.detect_reference(str(path), default_reference="hg38") == "hg19"


def test_the_three_character_tokens_need_word_boundaries(gatk_api, tmp_path):
    """Unanchored, `b38` is a substring, not a token."""
    path = tmp_path / "sample_job.unknown"
    path.write_text("sample_ab38cd analysis notes\n", encoding="utf-8")

    assert gatk_api.detect_reference(str(path), default_reference="hg19") == "hg19"


# --------------------------------------------------------------------------
# What /variant-call does with the answer
# --------------------------------------------------------------------------


@pytest.fixture()
def no_background_thread(gatk_api, monkeypatch):
    """Stop the HaplotypeCaller worker; only the reference decision is under test."""

    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(gatk_api.threading, "Thread", NoThread)


@pytest.fixture()
def hg19_reference_fasta(gatk_api):
    for key in ("hg19", "grch37"):
        path = Path(gatk_api.REFERENCE_PATHS[key])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(">chr1\nACGTACGTACGT\n", encoding="utf-8")


def _post_bam(client, body, reference_genome):
    return client.post(
        "/variant-call",
        files={"file": ("sample.bam", body, "application/octet-stream")},
        data={"reference_genome": reference_genome},
    )


def test_header_evidence_still_overrides_the_form_field(
    client,
    gatk_api,
    samtools,
    reference_fasta,
    hg19_reference_fasta,
    no_background_thread,
):
    """`reference_genome` is declared Form("hg38") and main.nf always sends one,
    so this service cannot tell a considered choice from an untouched default.
    A header can be told from a default, so the header wins."""
    samtools.header = HG19_SQ

    resp = _post_bam(client, b"\x1f\x8b" + b"\x00" * 32, "hg38")

    assert resp.status_code == 200, resp.text
    assert gatk_api.jobs[resp.json()["job_id"]]["reference_genome"] == "hg19"


def test_an_alias_that_resolves_to_one_file_is_not_an_override(
    client,
    gatk_api,
    samtools,
    reference_fasta,
    hg19_reference_fasta,
    no_background_thread,
):
    """hg38 and grch38 are one file -- REFERENCE_PATHS gives both the same path
    string -- so rewriting the caller's name would be churn with no effect."""
    samtools.header = GRCH38_SQ

    resp = _post_bam(client, b"\x1f\x8b" + b"\x00" * 32, "grch38")

    assert resp.status_code == 200, resp.text
    assert gatk_api.jobs[resp.json()["job_id"]]["reference_genome"] == "grch38"


@pytest.mark.parametrize(
    "header,requested,expected",
    [
        # The naming the header uses decides which GRCh37 FASTA can be used, and
        # an assembly-level comparison gets both of these wrong: it would fire on
        # neither (they are all GRCh37) and leave a b37-named file pointed at
        # ucsc.hg19.fasta, or an hg19-named file at human_g1k_v37.fasta.
        (B37_SQ, "hg19", "grch37"),
        (HG19_SQ, "grch37", "hg19"),
        # And the same file described consistently needs no change at all.
        (B37_SQ, "grch37", "grch37"),
        (HG19_SQ, "hg19", "hg19"),
    ],
)
def test_the_two_grch37_references_are_not_swapped_for_each_other(
    client,
    gatk_api,
    samtools,
    reference_fasta,
    hg19_reference_fasta,
    no_background_thread,
    header,
    requested,
    expected,
):
    """Same assembly, two FASTAs, differently named contigs. Aligning against
    the wrong one of the pair fails on incompatible contigs, so the choice
    between them has to follow the header rather than the form field."""
    samtools.header = header

    resp = _post_bam(client, b"\x1f\x8b" + b"\x00" * 32, requested)

    assert resp.status_code == 200, resp.text
    chosen = gatk_api.jobs[resp.json()["job_id"]]["reference_genome"]
    assert chosen == expected
    # The real test: the FASTA picked is the one whose contigs the file names.
    assert gatk_api.REFERENCE_PATHS[chosen] == gatk_api.REFERENCE_PATHS[expected]


def test_planted_bytes_do_not_change_the_reference_on_the_route(
    client,
    gatk_api,
    samtools,
    reference_fasta,
    hg19_reference_fasta,
    no_background_thread,
):
    """End to end: the false positive can no longer switch the assembly."""
    samtools.header = GRCH38_SQ

    resp = _post_bam(client, b"\x1f\x8b" + b"b37" * 64 + b"\x00" * 16, "hg38")

    assert resp.status_code == 200, resp.text
    assert gatk_api.jobs[resp.json()["job_id"]]["reference_genome"] == "hg38"


# --- sink 1: detect_reference -------------------------------------------------


def test_sink_detect_reference_never_builds_a_shell_string(
    gatk_api, samtools, tmp_path
):
    hostile = tmp_path / PAYLOAD_FILENAME.replace("/", "_")
    hostile.write_bytes(b"\x1f\x8b")

    gatk_api.detect_reference(str(hostile), default_reference=None)

    header_calls = [c for c in samtools.calls if "view" in str(c["cmd"])]
    assert header_calls, "detect_reference did not shell out at all"
    for call in header_calls:
        assert isinstance(
            call["cmd"], (list, tuple)
        ), f"string command: {call['cmd']!r}"
        assert call["kwargs"].get("shell") is not True


# --- sink 2: samtools index ---------------------------------------------------


def test_sink_samtools_index_never_builds_a_shell_string(gatk_api, samtools, tmp_path):
    hostile = str(tmp_path / PAYLOAD_FILENAME.replace("/", "_"))

    gatk_api.index_bam_file("probe-job", hostile)

    index_calls = [c for c in samtools.calls if "index" in str(c["cmd"])]
    assert index_calls, "index_bam_file did not shell out at all"
    for call in index_calls:
        assert isinstance(
            call["cmd"], (list, tuple)
        ), f"string command: {call['cmd']!r}"
        assert call["kwargs"].get("shell") is not True
        # The path is one argv element, so `;` is data, not an operator.
        assert hostile in call["cmd"]


# --- sink 3: GATK HaplotypeCaller ---------------------------------------------


def test_sink_haplotypecaller_keeps_metacharacters_as_single_tokens(gatk_api):
    hostile_input = "/tmp/w/x;touch /tmp/pwned;.bam"
    hostile_regions = "chr1;touch /tmp/pwned2"

    argv = gatk_api.build_haplotypecaller_argv(
        "-Xmx4G",
        "/reference/hg38.fa",
        hostile_input,
        "/tmp/w/out.vcf",
        regions=hostile_regions,
        excluded_contigs=["chrEBV;id"],
    )

    assert isinstance(argv, list)
    # Each hostile value survives as exactly one element -- never split, never joined
    # into something a shell would re-parse.
    assert hostile_input in argv
    assert hostile_regions in argv
    assert "chrEBV;id" in argv
    assert argv[argv.index("-I") + 1] == hostile_input
    assert argv[argv.index("-L") + 1] == hostile_regions
    # java_options used to be wrapped in shell quotes; as argv it needs none.
    assert "-Xmx4G" in argv
    assert not any("'" in element for element in argv)


@pytest.mark.parametrize(
    "value, expected",
    [("20g", 20), ("20G", 20), ("12", 12), ("16384m", 16), ("8192M", 8), ("lots", 20)],
)
def test_max_memory_parses_every_spelling(gatk_api, value, expected):
    """`20G` used to raise inside the large-file branch (only a lowercase `g` was
    stripped), so an uppercase MAX_MEMORY silently fell back to the pinned 20G."""
    assert gatk_api.parse_heap_gb(value) == expected


def test_the_default_heap_is_unchanged(gatk_api):
    """MAX_MEMORY defaults to 20g, so the flags are exactly what was hard-coded."""
    assert (
        gatk_api.haplotypecaller_java_options(0.5, 16.0, "20g")
        == "-Xms20G -Xmx20G -XX:ParallelGCThreads=2"
    )
    assert (
        gatk_api.haplotypecaller_java_options(5.0, 64.0, "20g")
        == "-Xms20G -Xmx20G -XX:ParallelGCThreads=2 -XX:+UseG1GC"
    )


def test_a_small_input_honours_max_memory(gatk_api):
    """Inputs under 2 GB pinned -Xmx20G whatever MAX_MEMORY said -- on a 16 GB host,
    a heap larger than the machine."""
    options = gatk_api.haplotypecaller_java_options(0.5, 16.0, "8g")
    assert "-Xmx8G" in options.split()
    assert "-Xms8G" in options.split()


def test_unreadable_host_memory_falls_back_to_max_memory(gatk_api):
    assert "-Xmx12G" in gatk_api.haplotypecaller_java_options(0.5, None, "12g").split()


def test_a_large_input_is_capped_by_host_memory_and_max_memory(gatk_api):
    assert "-Xmx11G" in gatk_api.haplotypecaller_java_options(5.0, 16.0, "20g").split()
    assert "-Xmx20G" in gatk_api.haplotypecaller_java_options(5.0, 64.0, "20G").split()


def test_module_has_no_shell_true_on_request_data(source):
    """Sweep every real `shell=True` in the module, parsed rather than grepped.

    Text matching would count this file's own prose about shell=True; the AST only
    sees actual keyword arguments, so the fence cannot be satisfied by rewording.
    """
    tree = ast.parse(source)

    # function name -> lines where it passes shell=True
    offenders = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Call):
                continue
            for kw in inner.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    offenders.setdefault(node.name, []).append(inner.lineno)

    # ensure_reference_dictionaries() is the only permitted survivor: it interpolates
    # REFERENCE_PATHS, a module constant built from env config, never request data.
    assert set(offenders) <= {"ensure_reference_dictionaries"}, offenders


# --- end to end ---------------------------------------------------------------


def test_uploaded_payload_filename_never_lands_on_disk(
    client, gatk_api, reference_fasta, samtools, monkeypatch
):
    """The whole point: the metacharacter must not reach the filesystem either."""
    started = []

    class NoThread:
        def __init__(self, *args, **kwargs):
            started.append(kwargs.get("target") or (args[0] if args else None))

        def start(self):
            pass

    monkeypatch.setattr(gatk_api.threading, "Thread", NoThread)

    resp = client.post(
        "/variant-call",
        files={"file": (PAYLOAD_FILENAME, b"BAM\x01", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text

    stored = gatk_api.jobs[resp.json()["job_id"]]["input_file"]
    assert ";" not in stored, f"payload reached the filesystem: {stored}"
    assert os.path.basename(stored).endswith(".bam")
    for call in samtools.calls:
        assert isinstance(call["cmd"], (list, tuple)), call["cmd"]


# --------------------------------------------------------------------------
# The reference is caller-chosen and must be checked against the file
#
# reference_genome is a user-supplied form field that reaches this service
# unvalidated. Upstream only checks that the named reference exists, never that it
# is the right one -- the last way this module could produce a wrong BAM rather
# than no BAM.
# --------------------------------------------------------------------------

# chr1 lengths are how detect_reference() tells the two builds apart.
HG38_HEADER = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"
HG19_HEADER = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n"


def _post_cram_with_body(client, body, reference_genome="hg38"):
    return client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", body, "application/octet-stream")},
        data={"reference_genome": reference_genome},
    )


def test_cram_whose_header_disagrees_with_the_requested_reference_is_refused(
    client, gatk_api, reference_fasta, samtools
):
    """An hg19 CRAM converted against hg38 yields real-looking, wrong coordinates."""
    samtools.header = HG19_HEADER
    before = _bam_files(gatk_api)

    resp = _post_cram_with_body(client, HG19_HEADER, reference_genome="hg38")

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "hg19" in detail and "hg38" in detail
    assert "mismatch" in detail.lower()
    assert samtools.ran("samtools", "sort") == []
    assert _bam_files(gatk_api) == before, "nothing may be written on a mismatch"


def test_matching_reference_is_accepted(client, gatk_api, reference_fasta, samtools):
    samtools.header = HG38_HEADER
    resp = _post_cram_with_body(client, HG38_HEADER, reference_genome="hg38")
    assert resp.status_code == 200, resp.text


def test_reference_aliases_are_not_treated_as_a_mismatch(
    client, gatk_api, reference_fasta, samtools
):
    """grch38 and hg38 name the same build; rejecting that pair is a false alarm."""
    samtools.header = HG38_HEADER
    resp = _post_cram_with_body(client, HG38_HEADER, reference_genome="grch38")
    assert resp.status_code == 200, resp.text


def test_undeterminable_reference_does_not_block_the_conversion(
    client, gatk_api, reference_fasta, samtools
):
    """detect_reference() knows only a couple of assemblies; unknown must not fail."""
    neutral = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:ctg1\tLN:1234\n"
    samtools.header = neutral
    resp = _post_cram_with_body(client, neutral, reference_genome="hg38")
    assert resp.status_code == 200, resp.text


def test_reference_detection_never_reaches_a_shell(source):
    """detect_reference() is now called on uploaded filenames, so no shell=True.

    A filename survives `os.path.basename` with `;` and `$(...)` intact, so handing
    that path to /bin/sh would be command injection.
    """
    body = source[
        source.index("def detect_reference(") : source.index(
            '@app.post("/variant-call")'
        )
    ]
    code = "\n".join(
        line for line in body.splitlines() if not line.strip().startswith("#")
    )
    assert not re.search(r"shell\s*=\s*True", code)


# --------------------------------------------------------------------------
# samtools can complain on stderr and still exit 0
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "complaint",
    [
        b"[E::cram_get_ref] Failed to populate reference for id 0",
        b"[W::sam_hdr_create] Reference sequence chr1 not found",
        b"warning: MD5 checksum mismatch for chr1",
        b"[W::bam_read1] truncated file",
    ],
)
def test_reference_complaint_on_stderr_is_not_swallowed(
    client, gatk_api, reference_fasta, samtools, complaint
):
    """rc=0 plus a reference complaint means real-looking records with wrong bases."""
    samtools.conversion_stderr = complaint
    before = _bam_files(gatk_api)

    resp = _post_cram_with_body(client, HG38_HEADER)

    assert resp.status_code == 500, resp.text
    assert resp.json().get("success") is not True
    assert _bam_files(gatk_api) == before


def test_benign_stderr_still_succeeds(client, gatk_api, reference_fasta, samtools):
    """Not every word on stderr is fatal, or nothing would ever convert."""
    samtools.conversion_stderr = b"[M::bam_sort_core] merging from 2 files"
    resp = _post_cram_with_body(client, HG38_HEADER)
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------
# An empty BAM is not a negative result
# --------------------------------------------------------------------------


def test_zero_record_output_is_refused(client, gatk_api, reference_fasta, samtools):
    """A header-only BAM passes size, magic, quickcheck and index -- and reads
    downstream as "no variants found" rather than "the input was empty"."""
    samtools.idxstats = [("chr1", 12, 0, 0), ("*", 0, 0, 0)]
    before = _bam_files(gatk_api)
    bai_before = sorted(Path(gatk_api.DATA_DIR).rglob("*.bai"))

    resp = _post_cram_with_body(client, HG38_HEADER)

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"].lower()
    assert "empty" in detail
    assert "no variants found" in detail, "the clinical misreading must be named"
    assert _bam_files(gatk_api) == before
    assert sorted(Path(gatk_api.DATA_DIR).rglob("*.bai")) == bai_before


def test_record_count_is_reported_and_read_from_the_index(
    client, gatk_api, reference_fasta, samtools
):
    samtools.idxstats = [("chr1", 12, 100, 3), ("*", 0, 0, 7)]
    resp = _post_cram_with_body(client, HG38_HEADER)

    assert resp.status_code == 200, resp.text
    assert resp.json()["records"] == 110
    # idxstats answers from the .bai, so counting must not stream the BAM.
    # (The input CRAM's idxstats, for the reference check, is not a count.)
    counts = [c for c in samtools.ran("samtools", "idxstats") if c[-1].endswith(".bam")]
    assert len(counts) == 1
    assert samtools.ran("samtools", "view", "-c") == []


def test_unplaced_reads_alone_still_count(client, gatk_api, reference_fasta, samtools):
    """A BAM of only unmapped reads is not empty; it lands in idxstats' '*' row."""
    samtools.idxstats = [("chr1", 12, 0, 0), ("*", 0, 0, 5)]
    resp = _post_cram_with_body(client, HG38_HEADER)
    assert resp.status_code == 200, resp.text
    assert resp.json()["records"] == 5


# --------------------------------------------------------------------------
# Sorting and indexing
#
# `samtools index` only works on coordinate-sorted input, and PyPGx, GATK and
# OptiType-from-BAM all want a sorted indexed BAM. Handing back an unsorted one
# turns "returns a fake file" into "returns a real file the pipeline cannot use".
# Sorting is the expensive step, so it is skipped when the header says it is
# already done.
# --------------------------------------------------------------------------


def _post_cram(client, samtools, header):
    samtools.header = header
    return client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )


def test_coordinate_sorted_input_is_not_re_sorted(
    client, gatk_api, reference_fasta, samtools
):
    """`view -b` preserves record order, so a sorted input needs no sort."""
    resp = _post_cram(client, samtools, COORDINATE_HEADER)
    assert resp.status_code == 200, resp.text

    assert samtools.ran("samtools", "sort") == [], "re-sorted an already-sorted input"
    argv = _conversion_argv(samtools)
    assert argv[:3] == ["samtools", "view", "-b"]
    # Threaded like the sort: single-threaded, a whole-genome CRAM took over an hour.
    assert argv[argv.index("-@") + 1] == gatk_api.SORT_THREADS
    assert resp.json()["sorted"] is False


@pytest.mark.parametrize(
    "header, why",
    [
        (UNSORTED_HEADER, "SO:unsorted"),
        (QUERYNAME_HEADER, "SO:queryname"),
        (HEADER_WITHOUT_SO, "@HD carries no SO: field"),
        (b"@SQ\tSN:chr1\tLN:12\n", "no @HD line at all"),
        (b"", "empty header"),
    ],
)
def test_input_that_is_not_coordinate_sorted_gets_sorted(
    client, gatk_api, reference_fasta, samtools, header, why
):
    """Anything not known to be coordinate-sorted must be sorted -- including a
    header that simply does not say, since guessing wrong yields an unindexable BAM."""
    resp = _post_cram(client, samtools, header)
    assert resp.status_code == 200, f"{why}: {resp.text}"

    argv = _conversion_argv(samtools)
    assert argv[:2] == ["samtools", "sort"], f"{why}: did not sort"
    assert resp.json()["sorted"] is True


def test_sort_writes_its_temp_files_into_the_scratch_dir(
    client, gatk_api, reference_fasta, samtools
):
    """samtools sort spills <prefix>.NNNN.bam. Those must never land on /data.

    The scratch dir is removed in the handler's finally block; the shared volume is
    not, so a leaked intermediate there would be the same class of bug as the one
    that put the output in container-private /tmp.
    """
    _post_cram(client, samtools, UNSORTED_HEADER)

    argv = _conversion_argv(samtools)
    assert "-T" in argv, "sort must be given an explicit temp prefix"
    prefix = Path(argv[argv.index("-T") + 1])
    scratch = Path(gatk_api.TEMP_DIR).resolve()
    assert scratch in prefix.resolve().parents
    results = (Path(gatk_api.DATA_DIR) / "results").resolve()
    assert results not in prefix.resolve().parents


def test_sort_runs_within_a_bounded_memory_budget(
    client, gatk_api, reference_fasta, samtools
):
    """This container's memory is shared with a 20 GiB GATK heap."""
    _post_cram(client, samtools, UNSORTED_HEADER)

    argv = _conversion_argv(samtools)
    assert argv[argv.index("-m") + 1] == gatk_api.SORT_MEMORY
    assert argv[argv.index("-@") + 1] == gatk_api.SORT_THREADS
    # A conservative default, not a guess-large one.
    assert gatk_api.SORT_MEMORY == "768M"
    assert gatk_api.SORT_THREADS == "2"


def test_sorting_a_cram_still_passes_the_reference(
    client, gatk_api, reference_fasta, samtools
):
    """`samtools sort` spells it --reference; -T is its temp prefix, not the FASTA."""
    _post_cram(client, samtools, UNSORTED_HEADER)

    argv = _conversion_argv(samtools)
    assert argv[argv.index("--reference") + 1] == str(reference_fasta)
    assert argv[argv.index("-T") + 1] != str(reference_fasta)


def test_output_is_indexed_whether_or_not_it_was_sorted(
    client, gatk_api, reference_fasta, samtools
):
    for header in (COORDINATE_HEADER, UNSORTED_HEADER):
        samtools.calls.clear()
        resp = _post_cram(client, samtools, header)
        assert resp.status_code == 200, resp.text

        # The input CRAM is indexed too, for the reference check; count the output.
        indexes = [
            c for c in samtools.ran("samtools", "index") if c[-1].endswith(".bam")
        ]
        assert len(indexes) == 1, f"{header!r}: expected one index call, got {indexes}"
        bam_path = resp.json()["bam_path"]
        assert indexes[0][-1] == bam_path
        assert resp.json()["bam_index"] == f"{bam_path}.bai"
        assert Path(f"{bam_path}.bai").exists()


def test_index_failure_is_not_reported_as_success(
    client, gatk_api, reference_fasta, samtools
):
    """An unindexed BAM is unusable downstream, so it must not ship."""
    samtools.fail["index"] = (1, b"[E::hts_idx_push] chromosome blocks not continuous")
    before = _bam_files(gatk_api)

    resp = _post_cram(client, samtools, COORDINATE_HEADER)

    assert resp.status_code == 500, resp.text
    assert resp.json().get("success") is not True
    assert "index" in resp.json()["detail"]
    assert _bam_files(gatk_api) == before, "unindexed BAM left on the shared volume"


def test_header_probe_reads_only_the_header(
    client, gatk_api, reference_fasta, samtools
):
    """`view -H` on a WGS CRAM must not stream the whole file to decide on sorting.

    Two probes run per CRAM: detect_reference()'s reference check and
    read_sort_order()'s. Both are header-only reads.
    """
    _post_cram(client, samtools, COORDINATE_HEADER)

    probes = [a for a in samtools.ran("samtools", "view") if "-H" in a]
    assert probes, "no header probe ran"
    for probe in probes:
        assert "-o" not in probe, "a probe must not write anything"
        assert "-b" not in probe, "a probe must not decode records"

    # read_sort_order() passes the reference so a CRAM header can be read at all.
    with_reference = [p for p in probes if "-T" in p]
    assert with_reference, f"no probe passed the reference: {probes}"
    assert with_reference[0][with_reference[0].index("-T") + 1] == str(reference_fasta)


def test_sam_route_sorts_an_unsorted_sam(client, gatk_api, samtools):
    """SAM is far more often unsorted than CRAM, so this path matters more here."""
    samtools.header = QUERYNAME_HEADER
    resp = client.post(
        "/sam-to-bam",
        files={"file": ("sample.sam", SAM_BODY, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text

    argv = _conversion_argv(samtools)
    assert argv[:2] == ["samtools", "sort"]
    # No reference is involved for SAM, sorted or not.
    assert "--reference" not in argv
    assert len(samtools.ran("samtools", "index")) == 1


def test_cram_to_bam_passes_argv_as_a_list_not_a_shell_string(
    client, gatk_api, reference_fasta, samtools
):
    """An uploaded filename reaches this command line; never hand it to a shell."""
    client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )
    for call in samtools.calls:
        assert isinstance(call["cmd"], (list, tuple)), call["cmd"]
        assert call["kwargs"].get("shell") is not True


def test_cram_to_bam_without_reference_fails_and_writes_nothing(
    client, gatk_api, monkeypatch
):
    missing = Path(gatk_api.TEMP_DIR) / "absent" / "nope.fasta"
    monkeypatch.setitem(gatk_api.REFERENCE_PATHS, "hg38", str(missing))
    calls = []
    monkeypatch.setattr(
        gatk_api.subprocess,
        "run",
        lambda cmd, *a, **k: calls.append(cmd),
    )
    before = _bam_files(gatk_api)

    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    assert resp.status_code == 400, resp.text
    assert "reference" in resp.json()["detail"].lower()
    assert calls == [], "no conversion should be attempted without a reference"
    assert _bam_files(gatk_api) == before


def test_cram_to_bam_reports_failure_when_samtools_fails(
    client, gatk_api, reference_fasta, monkeypatch
):
    monkeypatch.setattr(
        gatk_api.subprocess,
        "run",
        lambda cmd, *a, **k: subprocess.CompletedProcess(
            cmd, 1, stdout=b"", stderr=b"[E::cram_get_ref] failed to populate reference"
        ),
    )
    before = _bam_files(gatk_api)

    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    assert resp.status_code == 500, resp.text
    assert resp.json().get("success") is not True
    assert "cram_get_ref" in resp.json()["detail"]
    assert _bam_files(gatk_api) == before


def test_cram_to_bam_rejects_a_silent_no_op(
    client, gatk_api, reference_fasta, monkeypatch
):
    """samtools exiting 0 without writing output must not become `success: true`."""
    monkeypatch.setattr(
        gatk_api.subprocess,
        "run",
        lambda cmd, *a, **k: subprocess.CompletedProcess(
            cmd, 0, stdout=b"", stderr=b""
        ),
    )
    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 500, resp.text
    assert resp.json().get("success") is not True


def test_cram_to_bam_rejects_output_that_is_not_a_bam(
    client, gatk_api, reference_fasta, monkeypatch
):
    """The whole defect was a non-BAM going downstream; check the magic bytes."""

    def fake_run(cmd, *args, **kwargs):
        argv = list(cmd)
        Path(argv[argv.index("-o") + 1]).write_bytes(b"Not a BAM at all")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(gatk_api.subprocess, "run", fake_run)
    before = _bam_files(gatk_api)

    resp = client.post(
        "/cram-to-bam",
        files={"file": ("sample.cram", b"CRAM\x03\x00", "application/octet-stream")},
        data={"reference_genome": "hg38"},
    )

    assert resp.status_code == 500, resp.text
    assert _bam_files(gatk_api) == before, "a non-BAM output must not be left on disk"


# --------------------------------------------------------------------------
# /sam-to-bam
# --------------------------------------------------------------------------

SAM_BODY = b"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:12\n"


def test_sam_to_bam_shells_out_to_samtools_view(client, gatk_api, samtools):
    resp = client.post(
        "/sam-to-bam",
        files={"file": ("sample.sam", SAM_BODY, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text

    argv = _conversion_argv(samtools)
    assert argv[:3] == ["samtools", "view", "-b"]
    # SAM carries its own @SQ header; no reference FASTA is involved.
    assert "-T" not in argv

    body = resp.json()
    assert body["success"] is True
    out = Path(body["bam_path"])
    assert argv[argv.index("-o") + 1] == str(out)
    assert out.read_bytes()[:2] == BAM_MAGIC


def test_sam_to_bam_reports_failure_when_samtools_fails(client, gatk_api, monkeypatch):
    monkeypatch.setattr(
        gatk_api.subprocess,
        "run",
        lambda cmd, *a, **k: subprocess.CompletedProcess(
            cmd, 1, stdout=b"", stderr=b"[E::sam_parse1] missing SAM header"
        ),
    )
    before = _bam_files(gatk_api)

    resp = client.post(
        "/sam-to-bam",
        files={"file": ("sample.sam", b"garbage\n", "text/plain")},
        data={"reference_genome": "hg38"},
    )

    assert resp.status_code == 500, resp.text
    assert resp.json().get("success") is not True
    assert "sam_parse1" in resp.json()["detail"]
    assert _bam_files(gatk_api) == before


def test_sam_to_bam_does_not_need_a_reference_genome(
    client, gatk_api, monkeypatch, samtools
):
    """A missing reference FASTA is fatal for CRAM but irrelevant for SAM."""
    monkeypatch.setitem(
        gatk_api.REFERENCE_PATHS, "hg38", str(Path(gatk_api.TEMP_DIR) / "absent.fasta")
    )
    resp = client.post(
        "/sam-to-bam",
        files={"file": ("sample.sam", SAM_BODY, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    # 200 alone would also hold for the placeholder implementation; the conversion
    # having actually run is what makes this a test of the fix rather than of a
    # hypothetical over-correction.
    assert _conversion_argv(samtools)[:3] == ["samtools", "view", "-b"]


# --------------------------------------------------------------------------
# BACKLOG 252 (gatk-api share): the shared-volume log must be bounded
# --------------------------------------------------------------------------


def test_progress_log_handler_is_rotating(gatk_api):
    """/data is a bind mount shared with the app; an unbounded log fills the host.

    Asserted against the handler list the module builds, not against
    `logging.root.handlers`: `basicConfig()` is a no-op once any handler is attached,
    which is exactly what has happened by the time pytest imports this module.
    """
    rotating = [
        h
        for h in gatk_api._log_handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert rotating, "no RotatingFileHandler built"

    progress = [h for h in rotating if h.baseFilename.endswith("gatk_progress.log")]
    assert progress, f"progress log not rotated: {[h.baseFilename for h in rotating]}"

    for handler in progress:
        assert 0 < handler.maxBytes <= 64 * 1024 * 1024
        assert handler.backupCount >= 1


def test_rotation_actually_caps_the_file(gatk_api, tmp_path, monkeypatch):
    """The bound has to hold in practice, not just as an attribute value."""
    monkeypatch.setattr(gatk_api, "LOG_MAX_BYTES", 512)
    monkeypatch.setattr(gatk_api, "LOG_BACKUP_COUNT", 1)
    target = tmp_path / "progress.log"

    handler = gatk_api._bounded_file_handler(str(target))
    probe = logging.getLogger("zaropgx-rotation-probe")
    probe.propagate = False
    probe.addHandler(handler)
    try:
        for _ in range(200):
            probe.error("x" * 100)
    finally:
        probe.removeHandler(handler)
        handler.close()

    assert target.stat().st_size <= 512 + 200, "live log outgrew maxBytes"
    assert (tmp_path / "progress.log.1").exists(), "no backup was rotated out"
    # backupCount=1 means exactly one backup is retained, never an unbounded chain.
    assert not (tmp_path / "progress.log.2").exists()


def test_plain_file_handlers_are_gone(source):
    assert "logging.FileHandler(" not in source


def test_unopenable_log_destination_is_skipped_not_fatal(gatk_api, tmp_path):
    """A read-only or absent log dir must not take the service down at import.

    That it does not is already proven by the `gatk_api` fixture importing at all on
    a host with no /var/log -- a raise there would error every test in this module.
    """
    assert (
        gatk_api._bounded_file_handler(str(tmp_path / "no" / "such" / "dir.log"))
        is None
    )


def test_a_skipped_log_destination_is_reported_loudly(gatk_api, tmp_path, caplog):
    """Degrading to console must not be silent.

    252 converged all five sidecars on "warn and keep running" rather than "raise
    at import". That trade is only defensible if the operator is told: a service
    quietly dropping its progress log is a shared volume that is not mounted, and
    the app will show no progress for this stage. gatk-api is the one of the five
    that can be imported out-of-container, so this is where the warning is
    exercised for real rather than asserted against source.
    """
    missing = str(tmp_path / "no" / "such" / "dir.log")
    before = len(gatk_api._log_file_errors)

    assert gatk_api._bounded_file_handler(missing) is None
    assert len(gatk_api._log_file_errors) == before + 1
    assert gatk_api._log_file_errors[-1][0] == missing

    probe = logging.getLogger("zaropgx-unopened-log-probe")
    with caplog.at_level(logging.WARNING, logger=probe.name):
        gatk_api._warn_about_unopened_logs(probe)

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "an unopenable log destination was skipped without a word"
    said = "\n".join(r.getMessage() for r in warnings)
    assert missing in said, f"the warning does not name the path: {said}"
    assert "console only" in said

    # Leave the module-level list as it was found; it is import-time state.
    del gatk_api._log_file_errors[before:]


def test_align_fastq_refuses_a_long_read_platform(
    client, gatk_api, monkeypatch, tmp_path
):
    """Nanopore read names are detected correctly -- and then refused.

    Repeated here, not only in the app's planner, because a hand-run
    `nextflow run --input_type fastq` reaches this route without the planner ever
    seeing the file. BwaSpark has no long-read preset and OptiType is short-read only.
    """
    fasta = tmp_path / "ref.fasta"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    image = tmp_path / "ref.fasta.img"
    image.write_bytes(b"not-a-real-index")
    monkeypatch.setattr(gatk_api, "ALIGN_REFERENCE_FASTA", str(fasta))
    monkeypatch.setattr(gatk_api, "ALIGN_INDEX_IMAGE", str(image))
    for suffix in gatk_api.ALIGN_BWA_INDEX_SUFFIXES:
        Path(str(fasta) + suffix).write_bytes(b"not-a-real-index")

    ont = b"".join(
        b"@0000%04d-aaaa-bbbb-cccc-dddddddddddd runid=abc read=%d ch=%d "
        b"start_time=2026-01-01T00:00:00Z\n%s\n+\n%s\n"
        % (i, i, 100 + i, b"ACGT" * 2500, b"I" * 10000)
        for i in range(20)
    )
    resp = client.post(
        "/align-fastq",
        files={"file": ("ont.fastq", ont, "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "ONT" in detail
    assert "minimap2" in detail


# --------------------------------------------------------------------------
# /align-fastq: paired-end
# --------------------------------------------------------------------------


def _illumina_fastq(n=30, mate=1, name_offset=0):
    return b"".join(
        b"@A00123:45:HXXXXDSXX:1:1101:%d:%d %d:N:0:ATCACG\n%s\n+\n%s\n"
        % (1000 + i + name_offset, 2000 + i, mate, b"A" * 100, b"I" * 100)
        for i in range(n)
    )


@pytest.fixture
def fake_alignment(gatk_api, monkeypatch, tmp_path):
    """GATK stubbed out on the Spark path (ALIGN_ENGINE=spark): record each step's
    argv and produce its -O output."""
    monkeypatch.setenv("ALIGN_ENGINE", "spark")
    fasta = tmp_path / "ref.fasta"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    image = tmp_path / "ref.fasta.img"
    image.write_bytes(b"not-a-real-index")
    monkeypatch.setattr(gatk_api, "ALIGN_REFERENCE_FASTA", str(fasta))
    monkeypatch.setattr(gatk_api, "ALIGN_INDEX_IMAGE", str(image))
    for suffix in gatk_api.ALIGN_BWA_INDEX_SUFFIXES:
        Path(str(fasta) + suffix).write_bytes(b"not-a-real-index")

    steps = {}

    def fake_run(job_label, argv, label):
        steps[label] = list(argv)
        out = argv[argv.index("-O") + 1]
        Path(out).write_bytes(b"BAM\x01")

    monkeypatch.setattr(gatk_api, "_run_align_step", fake_run)
    monkeypatch.setattr(gatk_api, "index_output_bam", lambda label, bam: bam + ".bai")
    monkeypatch.setattr(
        gatk_api, "count_mapped_and_unmapped", lambda label, bam, idx: (100, 0)
    )
    return steps


def test_align_fastq_single_end_argv(client, fake_alignment):
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["paired"] is False
    assert "-F2" not in fake_alignment["FastqToSam"]
    bwa = fake_alignment["BwaSpark"]
    assert bwa[bwa.index("--single-end-alignment") + 1] == "true"


def test_align_fastq_paired_end_argv(client, fake_alignment):
    """Two mates: FastqToSam gets -F2, BwaSpark runs paired, and the answer says so."""
    resp = client.post(
        "/align-fastq",
        files={
            "file": ("reads_1.fastq", _illumina_fastq(mate=1), "text/plain"),
            "file2": ("reads_2.fastq", _illumina_fastq(mate=2), "text/plain"),
        },
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["paired"] is True
    fq2sam = fake_alignment["FastqToSam"]
    assert "-F2" in fq2sam
    # The two mates must not have been sanitised onto the same path.
    assert fq2sam[fq2sam.index("-F1") + 1] != fq2sam[fq2sam.index("-F2") + 1]
    bwa = fake_alignment["BwaSpark"]
    assert bwa[bwa.index("--single-end-alignment") + 1] == "false"


def test_align_fastq_refuses_mates_from_different_platforms(client, fake_alignment):
    """PL: carries one answer; two files that disagree are not one run."""
    dnbseq = b"".join(
        b"@FP200007900L1C%03dR038%08d\n%s\n+\n%s\n" % (i, i, b"A" * 100, b"I" * 100)
        for i in range(1, 31)
    )
    resp = client.post(
        "/align-fastq",
        files={
            "file": ("r1.fastq", _illumina_fastq(), "text/plain"),
            "file2": ("r2.fastq", dnbseq, "text/plain"),
        },
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 422, resp.text
    assert "same sequencing run" in resp.json()["detail"]
    assert "FastqToSam" not in fake_alignment, "no GATK work before the check"


def test_align_fastq_cap_is_shared_across_both_mates(
    client, gatk_api, fake_alignment, monkeypatch
):
    """Each mate under the cap, the pair over it: still refused."""
    one = _illumina_fastq()
    monkeypatch.setattr(gatk_api, "FASTQ_MAX_UPLOAD_BYTES", int(len(one) * 1.5))
    resp = client.post(
        "/align-fastq",
        files={
            "file": ("r1.fastq", one, "text/plain"),
            "file2": ("r2.fastq", _illumina_fastq(mate=2), "text/plain"),
        },
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 413, resp.text
    assert "both mates" in resp.json()["detail"]


def test_align_fastq_warms_the_index_image_before_bwaspark(
    client, gatk_api, fake_alignment, monkeypatch
):
    """BwaSpark memory-maps the 5.4 GB index image and reads it at random.

    With the image on a Windows-backed mount (WSL's 9P, where ZAROPGX_ALIGN_REFERENCE
    puts it to keep large files off C:), every page fault on a cold cache is a 9P round
    trip. Measured 2026-09-26 after a reboot: the executor sat in p9_client_rpc for 8+
    minutes having read 110 MB, and a sequential pre-read of the image -- 150 s cold,
    25 s warm -- is what got it moving. Order matters: warming after BwaSpark starts is
    warming too late.
    """
    order = []
    real_run = gatk_api._run_align_step

    def recording_run(job_label, argv, label):
        order.append(label)
        real_run(job_label, argv, label)

    monkeypatch.setattr(gatk_api, "_run_align_step", recording_run)
    monkeypatch.setattr(
        gatk_api, "_warm_index_image", lambda label, path: order.append("warm")
    )

    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    assert "warm" in order
    assert order.index("warm") < order.index("BwaSpark")


def test_warming_reads_the_whole_image(gatk_api, tmp_path):
    """A partial read would leave the rest to fault in over 9P, which is the stall."""
    image = tmp_path / "idx.img"
    image.write_bytes(b"x" * (3 * 1024 * 1024 + 17))
    assert gatk_api._warm_index_image("t", str(image)) == image.stat().st_size


@pytest.mark.parametrize("mapped, unmapped", [(0, 1000), (10, 990), (400, 600)])
def test_align_fastq_refuses_reads_that_do_not_align(
    client, gatk_api, fake_alignment, monkeypatch, mapped, unmapped
):
    """Every FASTQ read comes out of BwaSpark as a record, mapped or not, so a record
    count of zero never happens. Found by review: the guard counted unmapped reads too,
    and a non-human FASTQ sailed through to a report of "nothing found"."""
    monkeypatch.setattr(
        gatk_api,
        "count_mapped_and_unmapped",
        lambda label, bam, idx: (mapped, unmapped),
    )
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert f"Only {mapped} of {mapped + unmapped} reads" in detail


def test_align_fastq_accepts_a_contaminated_but_human_sample(
    client, gatk_api, fake_alignment, monkeypatch
):
    """Saliva samples carry bacterial DNA; 70% aligned is still a human sample."""
    monkeypatch.setattr(
        gatk_api, "count_mapped_and_unmapped", lambda label, bam, idx: (700, 300)
    )
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------
# /align-fastq: refuse up front what the disk cannot hold
# --------------------------------------------------------------------------
#
# Nothing the lane writes is deleted until the request ends, so a FASTQ too large for
# the free disk used to find out an hour in, by filling it. A full host disk takes the
# rest of the machine with it (2026-10-13: the desktop session crashed).


def _free_disk(monkeypatch, free_for):
    """Report `free_for(path)` bytes free wherever the endpoint asks."""
    real = shutil.disk_usage
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: real(path)._replace(free=free_for(path))
    )


def test_align_fastq_refuses_before_any_gatk_work_when_the_disk_is_short(
    client, fake_alignment, monkeypatch
):
    _free_disk(monkeypatch, lambda path: 1)
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 507, resp.text
    assert "GB is free" in resp.json()["detail"]
    assert not fake_alignment, "no GATK step may start once the disk is known short"


def test_the_disk_check_counts_both_mates_at_the_factor(
    client, gatk_api, fake_alignment, monkeypatch
):
    """Exactly enough is enough; one byte less is not. Both mates are counted,
    plain FASTQ as its gzipped size (FASTQ_PLAIN_TO_GZIP)."""
    r1, r2 = _illumina_fastq(mate=1), _illumina_fastq(mate=2)
    needed = math.ceil(
        (len(r1) + len(r2))
        / gatk_api.FASTQ_PLAIN_TO_GZIP
        * gatk_api.FASTQ_ALIGN_DISK_FACTOR
    )
    files = {
        "file": ("reads_1.fastq", r1, "text/plain"),
        "file2": ("reads_2.fastq", r2, "text/plain"),
    }

    _free_disk(monkeypatch, lambda path: needed - 1)
    resp = client.post("/align-fastq", files=files, data={"reference_genome": "hg38"})
    assert resp.status_code == 507, resp.text

    _free_disk(monkeypatch, lambda path: needed)
    resp = client.post("/align-fastq", files=files, data={"reference_genome": "hg38"})
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("short", ["work_dir", "output_dir"])
def test_the_disk_check_asks_each_filesystem_for_all_of_it(
    client, gatk_api, fake_alignment, monkeypatch, short
):
    """The intermediates go to TMPDIR and the result to /data. In the container
    those are different mounts that usually share one host disk, and nothing in
    here can tell, so a shortfall on either refuses."""

    def free_for(path):
        on_data = str(path).startswith(gatk_api.DATA_DIR)
        return 1 if on_data == (short == "output_dir") else 10**15

    _free_disk(monkeypatch, free_for)
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 507, resp.text


def test_the_disk_refusal_says_what_is_needed_and_what_is_free(
    gatk_api, monkeypatch, tmp_path
):
    """Sized from the file a shared input links to, not the link itself."""
    reads = tmp_path / "reads.fastq.gz"
    with open(reads, "wb") as handle:
        handle.write(b"\x1f\x8b")  # gzip magic
        handle.truncate(2 * 1024**3)  # sparse: 2 GB by size, nothing on disk
    link = tmp_path / "linked.fastq.gz"
    link.symlink_to(reads)
    _free_disk(monkeypatch, lambda path: 5 * 1024**3)
    monkeypatch.setattr(gatk_api, "FASTQ_ALIGN_DISK_FACTOR", 9)

    refusal = gatk_api._alignment_disk_refusal([str(link)], tmp_path, tmp_path)

    assert refusal.status_code == 507
    assert "2.0 GB of reads needs about 18.0 GB of free disk" in refusal.detail
    assert "5.0 GB is free" in refusal.detail
    assert "nf-core/sarek" in refusal.detail, "the refusal must name the way out"


def test_a_plain_fastq_is_asked_for_its_gzipped_size(gatk_api, monkeypatch, tmp_path):
    """The factor is per gzipped byte; a plain FASTQ is several times larger."""
    reads = tmp_path / "reads.fastq"
    with open(reads, "wb") as handle:
        handle.write(b"@r1")
        handle.truncate(3 * 1024**3)
    monkeypatch.setattr(gatk_api, "FASTQ_ALIGN_DISK_FACTOR", 9)
    monkeypatch.setattr(gatk_api, "FASTQ_PLAIN_TO_GZIP", 3)
    _free_disk(monkeypatch, lambda path: 9 * 1024**3)
    assert gatk_api._alignment_disk_refusal([str(reads)], tmp_path, tmp_path) is None
    _free_disk(monkeypatch, lambda path: 9 * 1024**3 - 1)
    refusal = gatk_api._alignment_disk_refusal([str(reads)], tmp_path, tmp_path)
    assert "3.0 GB of reads needs about 9.0 GB" in refusal.detail


def test_enough_disk_is_no_refusal(gatk_api, monkeypatch, tmp_path):
    reads = tmp_path / "reads.fastq"
    reads.write_bytes(b"x" * 100)
    _free_disk(monkeypatch, lambda path: 100 * gatk_api.FASTQ_ALIGN_DISK_FACTOR)
    assert gatk_api._alignment_disk_refusal([str(reads)], tmp_path, tmp_path) is None


# ---------------------------------------------------------------------------
# The Spark steps take a thread cap and, when set, a heap (ALIGN_SPARK_*)
# ---------------------------------------------------------------------------


def _spark_master(argv):
    return argv[argv.index("--spark-master") + 1]


def test_every_spark_step_is_capped_not_local_star(
    client, fake_alignment, monkeypatch, gatk_api
):
    """Unset, Spark took local[*]: every host thread (2026-12-15, ~29 GB on a
    20-thread host)."""
    monkeypatch.delenv("ALIGN_SPARK_THREADS", raising=False)
    monkeypatch.delenv("ALIGN_SPARK_HEAP", raising=False)
    monkeypatch.setattr(gatk_api, "available_cpus", lambda: 20)
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    for step in ("BwaSpark", "MarkDuplicatesSpark"):
        argv = fake_alignment[step]
        assert _spark_master(argv) == "local[8]", step
        assert "--java-options" not in argv, step
        assert argv[:2] == ["gatk", step]


def test_the_settings_reach_both_spark_steps(client, fake_alignment, monkeypatch):
    monkeypatch.setenv("ALIGN_SPARK_THREADS", "3")
    monkeypatch.setenv("ALIGN_SPARK_HEAP", "6G")
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    for step in ("BwaSpark", "MarkDuplicatesSpark"):
        argv = fake_alignment[step]
        assert _spark_master(argv) == "local[3]", step
        # A wrapper option, so before the tool name.
        assert argv[:4] == ["gatk", "--java-options", "-Xmx6g", step], step
    # Not a Spark tool: untouched.
    assert "--spark-master" not in fake_alignment["FastqToSam"]


@pytest.mark.parametrize("raw", ["0", "-2", "many", "2.5"])
def test_a_bad_thread_setting_falls_back_to_the_default(gatk_api, monkeypatch, raw):
    monkeypatch.setenv("ALIGN_SPARK_THREADS", raw)
    monkeypatch.setattr(gatk_api, "available_cpus", lambda: 4)
    assert gatk_api.spark_threads() == 4


@pytest.mark.parametrize("raw", ["8", "8gb", "0g", "-1g", "8 g"])
def test_a_bad_heap_setting_is_ignored(gatk_api, monkeypatch, raw):
    monkeypatch.setenv("ALIGN_SPARK_HEAP", raw)
    assert gatk_api.spark_heap() is None


def test_the_default_is_the_containers_cpus_up_to_eight(gatk_api, monkeypatch):
    monkeypatch.delenv("ALIGN_SPARK_THREADS", raising=False)
    monkeypatch.setattr(gatk_api, "available_cpus", lambda: 4)
    assert gatk_api.spark_threads() == 4
    monkeypatch.setattr(gatk_api, "available_cpus", lambda: 64)
    assert gatk_api.spark_threads() == 8


def test_available_cpus_honours_the_cgroup_quota(gatk_api, monkeypatch):
    """`docker run --cpus 4` sets cpu.max, not the affinity: the JVM-visible count
    stays at every host thread."""
    real_open = open

    def fake_open(path, *a, **k):
        if path == "/sys/fs/cgroup/cpu.max":
            import io

            return io.StringIO("400000 100000\n")
        return real_open(path, *a, **k)

    monkeypatch.setattr(gatk_api.os, "sched_getaffinity", lambda pid: set(range(20)))
    monkeypatch.setattr("builtins.open", fake_open)
    assert gatk_api.available_cpus() == 4


# --- bwa mem, the default engine ------------------------------------------------


@pytest.fixture
def fake_bwa(gatk_api, monkeypatch, tmp_path):
    """The bwa path (ALIGN_ENGINE unset), its pipe stubbed: record the stages and
    write the BAM the last one names."""
    monkeypatch.delenv("ALIGN_ENGINE", raising=False)
    fasta = tmp_path / "ref.fasta"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    for suffix in gatk_api.ALIGN_BWA_INDEX_SUFFIXES:
        Path(str(fasta) + suffix).write_bytes(b"not-a-real-index")
    monkeypatch.setattr(gatk_api, "ALIGN_REFERENCE_FASTA", str(fasta))
    # No .img: the bwa path must not need GATK's index image.
    monkeypatch.setattr(gatk_api, "ALIGN_INDEX_IMAGE", str(tmp_path / "absent.img"))

    pipes = []

    def fake_pipe(job_label, stages, label):
        pipes.append([list(stage) for stage in stages])
        Path(stages[-1][-1]).write_bytes(b"BAM\x01")

    def no_gatk(*args, **kwargs):
        raise AssertionError("the bwa path ran a GATK step")

    monkeypatch.setattr(gatk_api, "_run_pipe", fake_pipe)
    monkeypatch.setattr(gatk_api, "_run_align_step", no_gatk)
    monkeypatch.setattr(gatk_api, "_warm_index_image", no_gatk)
    monkeypatch.setattr(gatk_api, "bwa_version", lambda: "0.7.19-r1273")
    monkeypatch.setattr(gatk_api, "index_output_bam", lambda label, bam: bam + ".bai")
    monkeypatch.setattr(
        gatk_api, "count_mapped_and_unmapped", lambda label, bam, idx: (100, 0)
    )
    return pipes


def test_bwa_is_the_default_engine(gatk_api, monkeypatch):
    monkeypatch.delenv("ALIGN_ENGINE", raising=False)
    assert gatk_api.align_engine() == "bwa"
    monkeypatch.setenv("ALIGN_ENGINE", " Spark ")
    assert gatk_api.align_engine() == "spark"
    monkeypatch.setenv("ALIGN_ENGINE", "bowtie")
    assert gatk_api.align_engine() == "bwa"


def test_align_fastq_with_bwa_single_end(client, fake_bwa):
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["paired"] is False and body["duplicates_marked"] is True
    assert body["aligner"] == "bwa mem 0.7.19-r1273"
    # Two pipes: bwa and fixmate to a file, then sort and markdup once bwa is done.
    (bwa, fixmate), (sort, markdup) = fake_bwa
    assert bwa[:2] == ["bwa", "mem"]
    assert "-p" not in bwa and "-C" not in bwa
    # One FASTQ after the reference, read as uploaded.
    reference = bwa.index(gatk_api_reference(bwa))
    assert len(bwa[reference + 1 :]) == 1
    read_group = bwa[bwa.index("-R") + 1]
    assert read_group.startswith("@RG\\tID:") and "\\tPL:ILLUMINA" in read_group
    assert fixmate[:3] == ["samtools", "fixmate", "-m"]
    assert sort[:2] == ["samtools", "sort"] and "-T" in sort
    assert sort[-1] == fixmate[-1], "sort reads what fixmate wrote"
    assert markdup[:2] == ["samtools", "markdup"]
    assert markdup[-1] == body["bam_path"]


def gatk_api_reference(argv):
    """The reference argument of a bwa mem argv: the one ending .fasta."""
    return next(arg for arg in argv if str(arg).endswith(".fasta"))


def test_align_fastq_with_bwa_paired_end(client, fake_bwa):
    resp = client.post(
        "/align-fastq",
        files={
            "file": ("reads_1.fastq", _illumina_fastq(mate=1), "text/plain"),
            "file2": ("reads_2.fastq", _illumina_fastq(mate=2), "text/plain"),
        },
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["paired"] is True
    bwa = fake_bwa[0][0]
    mates = bwa[bwa.index(gatk_api_reference(bwa)) + 1 :]
    assert len(mates) == 2 and mates[0] != mates[1]


def test_bwa_threads_are_capped(gatk_api, monkeypatch):
    monkeypatch.setattr(gatk_api, "available_cpus", lambda: 20)
    assert gatk_api.bwa_threads() == 8
    monkeypatch.setattr(gatk_api, "available_cpus", lambda: 4)
    assert gatk_api.bwa_threads() == 4
    bwa = gatk_api.bwa_mem_pipeline(["r1.fq"], "/out.bam", "/work")[0][0]
    assert bwa[bwa.index("-t") + 1] == "4"
    # A fixed batch, so the output does not depend on the threads.
    assert "-K" in bwa


@pytest.mark.parametrize("align_with", ["bwa", "spark"])
def test_each_engine_asks_for_its_own_index(
    client, gatk_api, monkeypatch, tmp_path, align_with
):
    monkeypatch.setenv("ALIGN_ENGINE", align_with)
    fasta = tmp_path / "ref.fasta"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    monkeypatch.setattr(gatk_api, "ALIGN_REFERENCE_FASTA", str(fasta))
    monkeypatch.setattr(gatk_api, "ALIGN_INDEX_IMAGE", str(tmp_path / "ref.fasta.img"))
    # The other align_with's index is there; this one's is not.
    if align_with == "bwa":
        Path(str(fasta) + ".img").write_bytes(b"x")
    else:
        for suffix in gatk_api.ALIGN_BWA_INDEX_SUFFIXES:
            Path(str(fasta) + suffix).write_bytes(b"x")
    resp = client.post(
        "/align-fastq",
        files={"file": ("r1.fastq", _illumina_fastq(), "text/plain")},
        data={"reference_genome": "hg38"},
    )
    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert f"ALIGN_ENGINE={align_with}" in detail
    if align_with == "bwa":
        assert "ref.fasta.bwt" in detail and ".img" not in detail
        assert "Build it with scripts/build-align-index.sh" in detail
    else:
        assert "ref.fasta.img" in detail
        assert "ALIGN_ENGINE=spark scripts/build-align-index.sh" in detail


def test_the_pipe_runs_its_stages_in_order(gatk_api, tmp_path):
    out = tmp_path / "out.txt"
    gatk_api._run_pipe(
        "t",
        [["printf", "a\\nb\\n"], ["sort", "-r"], ["sh", "-c", f"cat > {out}"]],
        "pipe",
    )
    assert out.read_text() == "b\na\n"


def test_a_failing_stage_is_named_not_the_one_it_starved(gatk_api, tmp_path):
    with pytest.raises(gatk_api.HTTPException) as caught:
        gatk_api._run_pipe(
            "t",
            [
                ["printf", "reads"],
                ["sh", "-c", "echo 'bad index' >&2; exit 3"],
                ["sh", "-c", f"cat > {tmp_path / 'out'}"],
            ],
            "bwa mem",
        )
    detail = caught.value.detail
    assert "failed in sh -c" in detail
    assert "bad index" in detail


def test_the_aligned_file_goes_once_it_is_sorted(gatk_api, tmp_path):
    first, out = tmp_path / "aligned.bam", tmp_path / "out.bam"
    gatk_api._run_pipes(
        "t",
        [
            # As fixmate does, the file it writes is its last argument.
            [["printf", "reads"], ["sh", "-c", 'cat > "$0"', str(first)]],
            [["cat", str(first)], ["sh", "-c", f"cat > {out}"]],
        ],
        "pipe",
    )
    assert out.read_text() == "reads"
    assert not first.exists()
