"""genome-downloader checks every fixed download against a pinned SHA-256.

The reference FASTAs (UCSC hg19 and hg38 over plain http, 1000 Genomes GRCh37,
PharmCAT's GRCh38 tarball), the 1000 Genomes analysis set behind the CRAM cache,
PharmCAT's positions VCF and regions BED, and the liftover chain were all
written to disk as served, with nothing to catch a corrupted or substituted file.
Each now carries the SHA-256 of the provider's file (taken from a download whose
MD5 matched the provider's published checksum), hashed while it streams and
checked before it moves into place. A mismatch is discarded with the reason in
/status; a pinned file left on disk that does not match is fetched again.

`docker/genome-downloader/downloader_api.py` runs in its own image and imports
tqdm, which the dev venv does not ship, so the fixture stubs it.
"""

import hashlib
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

from tests import compose_pins

SOURCE = (
    Path(__file__).resolve().parent.parent
    / "docker"
    / "genome-downloader"
    / "downloader_api.py"
)

PINNED = {
    "hg19": "ac73947d38df63ccb00724520a5c31d880c1ca423702ca7ccb7e6c2182a362d9",
    "hg38": "c1dd87068c254eb53d944f71e51d1311964fce8de24d6fc0effc9c61c01527d4",
    "grch37": "8b6c538abf0dd92d3f3020f36cc1dd67ce004ffa421c2781205f1eb690bdb442",
    "pharmcat_grch38": "7aeb9c9b7ddb262aab32fe97a48317a4a54d97680dea27b81af4561cf502f839",
    "pharmcat_positions": "4f2d3a65986dc34cf1cd420ae534e9ec48f88979dbb713e7ed2bb96e47ff0fd3",
    "pharmcat_regions": "eaabd6b3c77b2896206071483be9365941a50b03509e1b53a31cc55c5e36b09f",
    "hg19_to_hg38_chain": "5c0598e500ceb5a78c73086929e8ef993aec309bcafb595139b53d440b125a1d",
    # The reverse chain, GRCh38 -> GRCh37, which expresses PharmCAT's GRCh38-only
    # position list in a GRCh37 gVCF's coordinates. Never applied to sample data.
    "hg38_to_hg19_chain": "14a712e8e147d9fc8e9d87d51977b46f6f8ddb93efbe5d0843d86b6205f587b1",
}
ANALYSIS_SET = "3b103f4742abfd54938fb0333e19ad067635c8eb86f1dbf0ce44b165c4292b50"


@pytest.fixture()
def downloader(tmp_path, monkeypatch):
    monkeypatch.delenv("PHARMCAT_VERSION", raising=False)
    fake_tqdm = types.ModuleType("tqdm")
    fake_tqdm.tqdm = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "tqdm", fake_tqdm)
    spec = importlib.util.spec_from_file_location("zaropgx_downloader_refs", SOURCE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.STATUS_FILE = str(tmp_path / "download_status.json")
    module.REF_CACHE_DIR = str(tmp_path / "ref_cache")
    return module


class _Response:
    def __init__(self, body: bytes):
        self.body = body
        self.headers = {"content-length": str(len(body))}

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i : i + chunk_size]


def _serve(downloader, monkeypatch, body: bytes):
    calls = []

    def get(*a, **k):
        calls.append(a)
        return _Response(body)

    monkeypatch.setattr(downloader.requests, "head", lambda *a, **k: _Response(body))
    monkeypatch.setattr(downloader.requests, "get", get)
    return calls


def test_every_fixed_download_is_pinned(downloader):
    pins = {g["name"]: g.get("sha256") for g in downloader.GENOMES}
    assert pins == PINNED
    (analysis_set,) = [s for s in downloader.REF_CACHE_SOURCES if s.get("url")]
    assert analysis_set["sha256"] == ANALYSIS_SET


def test_pharmcat_files_come_from_the_release_tag_not_development(downloader):
    urls = {g["name"]: g["url"] for g in downloader.GENOMES}
    assert urls["pharmcat_regions"] == (
        "https://github.com/PharmGKB/PharmCAT/raw/v3.5.1/pharmcat_regions.bed"
    )
    assert all("/development/" not in url for url in urls.values())


def test_a_pharmcat_release_without_pins_is_fetched_unpinned(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMCAT_VERSION", "9.9.9")
    fake_tqdm = types.ModuleType("tqdm")
    fake_tqdm.tqdm = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "tqdm", fake_tqdm)
    spec = importlib.util.spec_from_file_location("zaropgx_downloader_v999", SOURCE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    pins = {g["name"]: g.get("sha256") for g in module.GENOMES}
    assert pins["pharmcat_positions"] is None
    assert pins["pharmcat_regions"] is None
    assert pins["hg38"] == PINNED["hg38"]


def test_the_download_is_hashed_as_it_streams_not_read_back(
    downloader, tmp_path, monkeypatch
):
    """A gigabyte FASTA should not be read a second time to check it."""
    body = b">chr1\nACGT\n" * 1000
    _serve(downloader, monkeypatch, body)

    def read_back(path):
        raise AssertionError(f"{path} was read back after download")

    monkeypatch.setattr(downloader, "sha256_of", read_back)
    dest = tmp_path / "hg38.fa.gz"

    ok = downloader.download_file(
        "http://x/hg38.fa.gz",
        str(dest),
        "hg38",
        sha256=hashlib.sha256(body).hexdigest(),
    )

    assert ok is True
    assert dest.read_bytes() == body


def test_a_corrupted_reference_download_is_discarded_and_says_why(
    downloader, tmp_path, monkeypatch
):
    _serve(downloader, monkeypatch, b"truncated")
    dest = tmp_path / "hg38.fa.gz"

    ok = downloader.download_file(
        "http://x/hg38.fa.gz", str(dest), "hg38", sha256=PINNED["hg38"]
    )

    assert ok is False
    assert not dest.exists() and not Path(f"{dest}.part").exists()
    error = downloader.download_status["genomes"]["hg38"]["error"]
    assert "SHA-256 mismatch" in error and PINNED["hg38"] in error


def _analysis_set(downloader, tmp_path, monkeypatch, sha256):
    src = {
        "name": "ref_cache_1kg_analysis_set",
        "url": "https://x/GRCh38_full_analysis_set_plus_decoy_hla.fa",
        "sha256": sha256,
        "fasta_path": str(tmp_path / "sources" / "analysis_set.fa"),
        "remove_after": True,
    }
    monkeypatch.setattr(downloader, "REF_CACHE_SOURCES", [src])
    return src


def test_the_cram_cache_source_is_verified_before_it_is_cached(
    downloader, tmp_path, monkeypatch
):
    fasta = b">chr1\nACGT\n>chr2\nGGCC\n"
    src = _analysis_set(downloader, tmp_path, monkeypatch, ANALYSIS_SET)
    _serve(downloader, monkeypatch, fasta)

    assert downloader.populate_reference_cache() is False

    entry = downloader.download_status["genomes"]["ref_cache_1kg_analysis_set"]
    assert "SHA-256 mismatch" in entry["error"] and ANALYSIS_SET in entry["error"]
    assert not Path(src["fasta_path"]).exists()
    assert not Path(downloader.REF_CACHE_DIR).exists(), "nothing cached from it"


def test_the_cram_cache_source_is_cached_when_it_matches(
    downloader, tmp_path, monkeypatch
):
    fasta = b">chr1\nACGT\n>chr2\nGGCC\n"
    src = _analysis_set(
        downloader, tmp_path, monkeypatch, hashlib.sha256(fasta).hexdigest()
    )
    _serve(downloader, monkeypatch, fasta)

    assert downloader.populate_reference_cache() is True

    assert not Path(src["fasta_path"]).exists(), "removed once cached"
    md5 = hashlib.md5(b"ACGT").hexdigest()
    assert Path(downloader.ref_cache_path(downloader.REF_CACHE_DIR, md5)).exists()


def test_a_wrong_cram_cache_source_left_on_disk_is_fetched_again(
    downloader, tmp_path, monkeypatch
):
    fasta = b">chr1\nACGT\n"
    src = _analysis_set(
        downloader, tmp_path, monkeypatch, hashlib.sha256(fasta).hexdigest()
    )
    Path(src["fasta_path"]).parent.mkdir(parents=True)
    Path(src["fasta_path"]).write_bytes(b">chr1\nTTTT\n")  # a stopped earlier run's
    calls = _serve(downloader, monkeypatch, fasta)

    assert downloader.populate_reference_cache() is True

    assert calls, "the wrong file was trusted instead of fetched again"
    md5 = hashlib.md5(b"ACGT").hexdigest()
    assert Path(downloader.ref_cache_path(downloader.REF_CACHE_DIR, md5)).exists()


def test_status_records_the_verified_hash(downloader):
    source = SOURCE.read_text(encoding="utf-8")
    loop = source[source.index("def download_genomes") :]
    assert '["sha256_verified"] = genome["sha256"]' in loop
    json.dumps(downloader.download_status)  # still serialisable


START_SH = SOURCE.parent.parent / "pharmcat" / "start.sh"


def test_pharmcat_fetches_no_reference_of_its_own():
    """The pharmcat image downloaded its GRCh38 into a volume of its own while the
    genome downloader staged the same pinned file under /reference, which nothing read:
    843 MB twice. It now links the downloader's copy (start.sh)."""
    start = (SOURCE.parent.parent / "pharmcat" / "start.sh").read_text(encoding="utf-8")
    assert "zenodo" not in start.lower()
    assert not re.search(r"^\s*(wget|curl)\b", start, re.M)
    assert 'reference_layout.path("pharmcat_grch38", "/reference")' in start


@pytest.mark.parametrize("matches", [True, False])
def test_the_e2e_staging_checks_the_zenodo_tarball(tmp_path, monkeypatch, matches):
    """scripts/stage-pharmcat-reference.py, for the stack with no downloads (CI): a
    tarball that is not the pinned one is discarded before it is unpacked."""
    import importlib.util
    import io
    import tarfile

    spec = importlib.util.spec_from_file_location(
        "stage_pharmcat_reference",
        SOURCE.parent.parent.parent / "scripts" / "stage-pharmcat-reference.py",
    )
    stage = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stage)
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as tar:
        for name in (
            "reference.fna.bgz",
            "reference.fna.bgz.fai",
            "reference.fna.bgz.gzi",
        ):
            info = tarfile.TarInfo(name)
            info.size = 4
            tar.addfile(info, io.BytesIO(b"data"))
    body = payload.getvalue()
    monkeypatch.setattr(stage, "ROOT", tmp_path)
    monkeypatch.setattr(
        stage.urllib.request,
        "urlretrieve",
        lambda url, dest: open(dest, "wb").write(body),
    )
    if matches:
        monkeypatch.setattr(
            stage.layout, "sha256", lambda key, *a: hashlib.sha256(body).hexdigest()
        )
    assert (stage.main() == 0) is matches
    fasta = stage.layout.path("pharmcat_grch38", tmp_path / "reference")
    assert fasta.exists() is matches


def test_ci_stages_pharmcats_reference_through_the_pinned_script():
    ci = (SOURCE.parent.parent.parent / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )
    assert "run: python3 scripts/stage-pharmcat-reference.py" in ci
    assert "path: reference/GRCh38/pharmcat" in ci


def test_the_e2e_stack_builds_what_compose_runs():
    """scripts/e2e-up.sh bakes the images CI's E2E runs. It kept its own PharmCAT
    default, which the 3.5.1 bump left at 3.4.0 while the Dockerfile's SHA-256 moved on,
    so CI downloaded 3.4.0's pipeline and failed its 3.5.1 checksum (2026-12-19). It now
    sets neither version and bakes with docker-bake.hcl's, which must be compose's."""
    root = SOURCE.parent.parent.parent
    e2e = (root / "scripts" / "e2e-up.sh").read_text(encoding="utf-8")
    assert "unset ZAROPGX_TAG PHARMCAT_VERSION" in e2e
    assert not re.search(r"^\s*(export\s+)?(ZAROPGX_TAG|PHARMCAT_VERSION)=", e2e, re.M)
    bake = (root / "docker-bake.hcl").read_text(encoding="utf-8")
    for name, value in (
        ("ZAROPGX_TAG", compose_pins.release_tag()),
        ("PHARMCAT_VERSION", compose_pins.pharmcat_version()),
    ):
        assert re.search(
            rf'variable "{name}" {{\s*default = "{re.escape(value)}"', bake
        ), f"docker-bake.hcl's {name} is not compose.yml's {value}"


def test_ci_stages_the_position_list_the_downloader_pins():
    """CI's E2E stack runs no download (compose.e2e.yml), so ci.yml fetches PharmCAT's
    position list itself. Same file, same pin, same PharmCAT release as compose's: a
    PharmCAT bump that left ci.yml behind would stage last release's positions, the
    startup check would remove them, and the array lane would skip."""
    root = SOURCE.parent.parent.parent
    ci = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    version = compose_pins.pharmcat_version()
    url = (
        f"https://github.com/PharmGKB/PharmCAT/releases/download/v{version}/"
        f"pharmcat_positions_{version}.vcf"
    )
    assert url in ci
    assert (
        f'echo "{PINNED["pharmcat_positions"]}  '
        'reference/pharmcat/pharmcat_positions.vcf"' in ci
    )
    # Read as text: compose's own `!reset` tag is not YAML a plain loader knows.
    overlay = (root / "compose.e2e.yml").read_text(encoding="utf-8")
    downloader = overlay[overlay.index("  genome-downloader:") :]
    downloader = downloader[: downloader.index("\n  pharmcat:")]
    assert "- DOWNLOAD_ON_STARTUP=false" in downloader


def test_every_genome_has_a_status_entry_the_startup_check_can_index(downloader):
    """GENOMES and download_status["genomes"] are two hand-written lists of the same
    names, and the startup path indexes the second by the first.

    Adding the reverse chain to GENOMES alone got the whole stack: verify_staged_pins()
    raised KeyError before uvicorn.run(), the container exited about six seconds in,
    and gatk-api and pypgx -- which wait on this service's health -- never started.
    restart: unless-stopped turns that into a crash loop. Every static test passed and
    the endpoint answered; only the E2E stack showed it.
    """
    named = [g["name"] for g in downloader.GENOMES]
    missing = [n for n in named if n not in downloader.download_status["genomes"]]
    assert not missing, (
        "in GENOMES with no download_status entry to index: "
        f"{', '.join(missing)} -- the service exits at startup"
    )


def test_the_startup_pin_check_runs_over_every_genome_without_raising(downloader):
    """The regression itself, rather than the bookkeeping that explains it.

    verify_staged_pins() is called at startup inside `except OSError`, so anything
    else it raises kills the process. This calls it the way startup does.
    """
    assert downloader.verify_staged_pins() is False
