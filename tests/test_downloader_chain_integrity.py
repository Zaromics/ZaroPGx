"""genome-downloader checks the liftover chain against a pinned SHA-256, not TLS.

hgdownload.soe.ucsc.edu's certificate chains to emSign's G3 roots, which Mozilla
removed from NSS on 2026-10-20 after eMudhra revoked G3 intermediates for CA
compromise; certifi 2026.10.19 dropped them too, so the https download of
hg19ToHg38.over.chain.gz failed on every fresh build. The chain now comes over
http and is checked against the SHA-256 of the file UCSC currently serves
(replaced 2026-12-16). A download that does not match is discarded, with the
reason in /status, and a wrong file already on disk is removed and fetched again:
no chain is better than a wrong one.

`docker/genome-downloader/downloader_api.py` runs in its own image and imports
tqdm, which the dev venv does not ship, so the fixture stubs it.
"""

import hashlib
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

SOURCE = (
    Path(__file__).resolve().parent.parent
    / "docker"
    / "genome-downloader"
    / "downloader_api.py"
)
# hg19ToHg38.over.chain.gz: 225,277 bytes, MD5 b98bdc3f4942e6b0f8b55fd830edc206
# (UCSC's goldenPath/hg19/liftOver/md5sum.txt).
CHAIN_SHA256 = "3830230bea2d5850e61b088edb25ec667eeb08df555a53ec3ac25c2a3542302d"


@pytest.fixture()
def downloader(tmp_path, monkeypatch):
    fake_tqdm = types.ModuleType("tqdm")
    fake_tqdm.tqdm = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "tqdm", fake_tqdm)
    spec = importlib.util.spec_from_file_location("zaropgx_downloader_chain", SOURCE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.STATUS_FILE = str(tmp_path / "download_status.json")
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
    monkeypatch.setattr(downloader.requests, "head", lambda *a, **k: _Response(body))
    monkeypatch.setattr(downloader.requests, "get", lambda *a, **k: _Response(body))


def _chain(downloader):
    (chain,) = [g for g in downloader.GENOMES if g["name"] == "hg19_to_hg38_chain"]
    return chain


def test_the_chain_is_pinned_and_not_trusted_to_tls(downloader):
    chain = _chain(downloader)
    assert chain["sha256"] == CHAIN_SHA256
    # The pin is the integrity check; https to UCSC would need a distrusted root.
    assert chain["url"] == (
        "http://hgdownload.soe.ucsc.edu/goldenPath/hg19/liftOver/"
        "hg19ToHg38.over.chain.gz"
    )


REVERSE_CHAIN_SHA256 = (
    "14a712e8e147d9fc8e9d87d51977b46f6f8ddb93efbe5d0843d86b6205f587b1"
)


def _reverse_chain(downloader):
    (chain,) = [g for g in downloader.GENOMES if g["name"] == "hg38_to_hg19_chain"]
    return chain


def test_the_reverse_chain_is_pinned_too(downloader):
    """The GRCh38->GRCh37 chain, which expresses PharmCAT's GRCh38-only position list in
    a GRCh37 gVCF's coordinates. Never applied to sample data -- only to that list."""
    chain = _reverse_chain(downloader)

    assert chain["sha256"] == REVERSE_CHAIN_SHA256
    assert chain["gz_path"] == "/reference/liftover/hg38ToHg19.over.chain.gz"


def test_the_reverse_chain_is_fetched_over_https(downloader):
    """Unlike the chain above. That one uses plain http because eMudhra's emSign G3
    roots were distrusted in October 2026, breaking verification for UCSC. UCSC has
    since migrated to Let's Encrypt -- as of 2026-11-12 hgdownload.soe.ucsc.edu chains
    through ISRG Root X1/X2 and verifies -- so the new entry uses https. The older
    entry is left as it is: changing it is its own decision, not a side effect here.
    """
    assert _reverse_chain(downloader)["url"] == (
        "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/liftOver/"
        "hg38ToHg19.over.chain.gz"
    )


def test_both_chain_pins_match_the_module_the_services_check_against(downloader):
    """genome-downloader checks a chain when it downloads it; gatk-api and the mtDNA
    service read it from the shared mount, where anything could have replaced it since,
    and check it again against app/utils/liftover_chain.py. Two copies of each pin, so
    this keeps them equal -- a drift would mean one service trusts what another
    refuses."""
    from app.utils.liftover_chain import CHAIN_SHA256 as MODULE_FORWARD
    from app.utils.liftover_chain import REVERSE_CHAIN_SHA256 as MODULE_REVERSE

    assert _chain(downloader)["sha256"] == MODULE_FORWARD
    assert _reverse_chain(downloader)["sha256"] == MODULE_REVERSE
    assert MODULE_FORWARD != MODULE_REVERSE, "the two chains are different files"


def test_a_download_that_matches_its_hash_is_kept(downloader, tmp_path, monkeypatch):
    body = b"chain 1000 chr1 10 + 0 10 chr1 10 + 0 10 1\n10\n"
    _serve(downloader, monkeypatch, body)
    dest = tmp_path / "hg19ToHg38.over.chain.gz"

    ok = downloader.download_file(
        "http://x/c.gz",
        str(dest),
        "hg19_to_hg38_chain",
        sha256=hashlib.sha256(body).hexdigest(),
    )

    assert ok is True
    assert dest.read_bytes() == body
    assert not Path(f"{dest}.part").exists()


def test_a_download_that_does_not_match_is_discarded_and_says_why(
    downloader, tmp_path, monkeypatch
):
    _serve(downloader, monkeypatch, b"<html>a captive portal or a tampered file</html>")
    dest = tmp_path / "hg19ToHg38.over.chain.gz"

    ok = downloader.download_file(
        "http://x/c.gz", str(dest), "hg19_to_hg38_chain", sha256=CHAIN_SHA256
    )

    assert ok is False
    assert not dest.exists(), "no chain is better than a wrong one"
    assert not Path(f"{dest}.part").exists()
    entry = downloader.download_status["genomes"]["hg19_to_hg38_chain"]
    assert entry["status"] == "error"
    assert "SHA-256 mismatch" in entry["error"]
    assert CHAIN_SHA256 in entry["error"]
    on_disk = json.loads(Path(downloader.STATUS_FILE).read_text(encoding="utf-8"))
    assert "SHA-256 mismatch" in on_disk["genomes"]["hg19_to_hg38_chain"]["error"]


def test_a_wrong_file_already_on_disk_is_removed(downloader, tmp_path):
    path = tmp_path / "hg19ToHg38.over.chain.gz"
    path.write_bytes(b"truncated or tampered")
    genome = {**_chain(downloader), "gz_path": str(path), "fasta_path": str(path)}

    downloader.discard_unverified(genome)

    assert not path.exists()


def test_a_matching_file_already_on_disk_is_kept(downloader, tmp_path):
    body = b"a chain"
    path = tmp_path / "hg19ToHg38.over.chain.gz"
    path.write_bytes(body)
    genome = {
        "name": "hg19_to_hg38_chain",
        "gz_path": str(path),
        "fasta_path": str(path),
        "sha256": hashlib.sha256(body).hexdigest(),
    }

    downloader.discard_unverified(genome)

    assert path.read_bytes() == body


def _chain_only(downloader, tmp_path, monkeypatch):
    """GENOMES cut down to the chain, everything under tmp_path."""
    chain = {
        **_chain(downloader),
        "gz_path": str(tmp_path / "chain" / "hg19ToHg38.over.chain.gz"),
        "fasta_path": str(tmp_path / "chain" / "hg19ToHg38.over.chain.gz"),
    }
    monkeypatch.setattr(downloader, "GENOMES", [chain])
    monkeypatch.setattr(downloader, "REFERENCE_DIR", str(tmp_path))
    monkeypatch.setattr(
        downloader, "DOWNLOAD_COMPLETE_FLAG", str(tmp_path / ".download_complete")
    )
    monkeypatch.setattr(downloader, "REF_CACHE_ENABLED", False)
    return chain


def _pin_to(downloader, monkeypatch, body: bytes):
    """Pin the cut-down chain entry to `body`, a stand-in for the real file."""
    (chain,) = downloader.GENOMES
    monkeypatch.setitem(chain, "sha256", hashlib.sha256(body).hexdigest())


def test_a_wrong_chain_fails_the_run_and_says_why(downloader, tmp_path, monkeypatch):
    chain = _chain_only(downloader, tmp_path, monkeypatch)
    _serve(downloader, monkeypatch, b"<html>captive portal</html>")

    downloader.download_genomes()

    entry = downloader.download_status["genomes"]["hg19_to_hg38_chain"]
    assert entry["status"] == "error"
    assert "SHA-256 mismatch" in entry["error"]
    assert "the liftover chain was not installed" in entry["error"]
    assert "proxy or captive portal" in entry["error"]
    assert "sha256_verified" not in entry
    assert not Path(chain["gz_path"]).exists()
    assert not (tmp_path / ".download_complete").exists()
    assert downloader.download_status["completed"] is False
    assert not list((tmp_path / "chain").glob("*.part"))


def test_a_wrong_chain_on_disk_is_replaced_by_the_run(
    downloader, tmp_path, monkeypatch
):
    chain = _chain_only(downloader, tmp_path, monkeypatch)
    good = b"chain 1 chr1 10 + 0 10 chr1 10 + 0 10 1\n10\n"
    _pin_to(downloader, monkeypatch, good)
    Path(chain["gz_path"]).parent.mkdir(parents=True)
    Path(chain["gz_path"]).write_bytes(b"left by an earlier run")
    _serve(downloader, monkeypatch, good)

    downloader.download_genomes()

    assert Path(chain["gz_path"]).read_bytes() == good
    assert (tmp_path / ".download_complete").exists()
    entry = downloader.download_status["genomes"]["hg19_to_hg38_chain"]
    assert entry["status"] == "ready"
    assert entry["sha256_verified"] == hashlib.sha256(good).hexdigest()


def test_a_run_starts_without_the_last_runs_verified_hash(
    downloader, tmp_path, monkeypatch
):
    _chain_only(downloader, tmp_path, monkeypatch)
    entry = downloader.download_status["genomes"]["hg19_to_hg38_chain"]
    entry.update(status="ready", sha256_verified=CHAIN_SHA256)
    _serve(downloader, monkeypatch, b"wrong")

    downloader.download_genomes()

    assert entry["status"] == "error"
    assert "sha256_verified" not in entry, "/status must not say error and verified"


def test_one_run_at_a_time(downloader, tmp_path, monkeypatch):
    _chain_only(downloader, tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        downloader.requests, "get", lambda *a, **k: calls.append(a) or _Response(b"")
    )
    downloader._download_lock.acquire()
    try:
        downloader.download_genomes()
    finally:
        downloader._download_lock.release()

    assert calls == [], "a second run started beside the first"
    assert downloader.download_status["in_progress"] is False


def test_downloads_use_a_unique_part_file_and_stay_readable(
    downloader, tmp_path, monkeypatch
):
    body = b"x" * 3000
    seen = []
    real_mkstemp = downloader.tempfile.mkstemp

    def mkstemp(**kwargs):
        fd, path = real_mkstemp(**kwargs)
        seen.append(path)
        return fd, path

    monkeypatch.setattr(downloader.tempfile, "mkstemp", mkstemp)
    _serve(downloader, monkeypatch, body)
    dest = tmp_path / "hg19ToHg38.over.chain.gz"
    Path(f"{dest}.part").write_bytes(b"stale")  # the old fixed name, left by 0.4.0

    ok = downloader.download_file(
        "http://x/c.gz",
        str(dest),
        "hg19_to_hg38_chain",
        sha256=hashlib.sha256(body).hexdigest(),
    )

    assert ok is True
    (part,) = seen
    assert part != f"{dest}.part" and part.endswith(".part")
    assert (dest.stat().st_mode & 0o777) == 0o644, "the other services read it"
    assert not Path(f"{dest}.part").exists()
    assert not list(tmp_path.glob("*.part"))


def test_requests_carry_timeouts(downloader, tmp_path, monkeypatch):
    seen = []

    def call(*a, **k):
        seen.append(k.get("timeout"))
        return _Response(b"x")

    monkeypatch.setattr(downloader.requests, "head", call)
    monkeypatch.setattr(downloader.requests, "get", call)
    downloader.download_file(
        "http://x/c.gz", str(tmp_path / "c.gz"), "hg19_to_hg38_chain"
    )

    assert seen == [(30, 300), (30, 300)]


def test_startup_rechecks_the_chain_on_a_finished_install(
    downloader, tmp_path, monkeypatch
):
    chain = _chain_only(downloader, tmp_path, monkeypatch)
    Path(chain["gz_path"]).parent.mkdir(parents=True)
    Path(chain["gz_path"]).write_bytes(b"swapped after it was verified")
    (tmp_path / ".download_complete").write_text("Completed")
    downloader.download_status["completed"] = True
    downloader.download_status["genomes"]["hg19_to_hg38_chain"].update(
        status="ready", sha256_verified=CHAIN_SHA256
    )

    assert downloader.verify_staged_pins() is True

    assert not Path(chain["gz_path"]).exists()
    assert not (tmp_path / ".download_complete").exists(), "so a run fetches it again"
    assert downloader.download_status["completed"] is False
    entry = downloader.download_status["genomes"]["hg19_to_hg38_chain"]
    assert entry["status"] == "pending" and "sha256_verified" not in entry


def test_startup_keeps_a_good_chain_and_the_flag(downloader, tmp_path, monkeypatch):
    chain = _chain_only(downloader, tmp_path, monkeypatch)
    good = b"a good chain"
    _pin_to(downloader, monkeypatch, good)
    Path(chain["gz_path"]).parent.mkdir(parents=True)
    Path(chain["gz_path"]).write_bytes(good)
    (tmp_path / ".download_complete").write_text("Completed")

    assert downloader.verify_staged_pins() is False

    assert Path(chain["gz_path"]).exists()
    assert (tmp_path / ".download_complete").exists()


def test_startup_runs_the_check_and_schedules_a_run_when_it_removes_one():
    source = SOURCE.read_text(encoding="utf-8")
    main = source[source.index('if __name__ == "__main__":') :]
    assert main.index("verify_staged_pins()") < main.index("schedule_download(")
    assert "if repinned or " in main


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_an_unreadable_pinned_file_does_not_stop_startup(
    downloader, tmp_path, monkeypatch
):
    """The startup check runs before uvicorn; an exception there kept the service
    from ever turning healthy, and gatk-api and pypgx wait on it."""
    chain = _chain_only(downloader, tmp_path, monkeypatch)
    path = Path(chain["gz_path"])
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    path.chmod(0)
    try:
        assert downloader.verify_staged_pins() is False
    finally:
        path.chmod(0o644)

    entry = downloader.download_status["genomes"]["hg19_to_hg38_chain"]
    assert entry["status"] == "error"
    assert "could not check" in entry["error"]
    saved = json.loads(Path(downloader.STATUS_FILE).read_text(encoding="utf-8"))
    assert saved["genomes"]["hg19_to_hg38_chain"]["status"] == "error"


def test_startup_survives_the_check_raising():
    source = SOURCE.read_text(encoding="utf-8")
    main = source[source.index('if __name__ == "__main__":') :]
    guarded = main[main.index("try:") : main.index("schedule_download(")]
    assert "repinned = verify_staged_pins()" in guarded
    assert "except OSError" in guarded and "repinned = False" in guarded


def test_a_post_while_a_run_holds_the_lock_is_already_running(downloader):
    from fastapi.testclient import TestClient

    downloader._download_lock.acquire()
    try:
        response = TestClient(downloader.app).post("/start-download")
    finally:
        downloader._download_lock.release()
    assert response.json() == {"status": "already_running"}


def test_a_run_clears_every_genomes_verified_hash_first(
    downloader, tmp_path, monkeypatch
):
    _chain_only(downloader, tmp_path, monkeypatch)
    other = downloader.download_status["genomes"]["hg38"]
    other["sha256_verified"] = "from an earlier run"
    _serve(downloader, monkeypatch, b"wrong")

    downloader.download_genomes()

    assert "sha256_verified" not in other


def test_a_failed_extraction_drops_the_verified_hash(downloader, tmp_path):
    entry = downloader.download_status["genomes"]["hg38"]
    entry["sha256_verified"] = "the download matched"
    bad = tmp_path / "hg38.fa.gz"
    bad.write_bytes(b"not gzip at all")

    assert downloader.extract_file(str(bad), str(tmp_path / "hg38.fa"), "hg38") is False

    assert entry["status"] == "error"
    assert "sha256_verified" not in entry, "/status must not say error and verified"


def test_a_run_limited_to_some_items_fetches_only_those(
    downloader, tmp_path, monkeypatch
):
    """With DOWNLOAD_ON_STARTUP=false the downloader still fetches what PharmCAT cannot
    start without, as PharmCAT itself did before 0.4.8, and nothing else. Such a run
    does not mark the tree complete: the rest is still to stage."""
    chain = _chain_only(downloader, tmp_path, monkeypatch)
    other = {
        **chain,
        "name": "hg38_to_hg19_chain",
        "gz_path": str(tmp_path / "chain" / "other.gz"),
        "fasta_path": str(tmp_path / "chain" / "other.gz"),
    }
    monkeypatch.setattr(downloader, "GENOMES", [chain, other])
    good = b"chain 1 chr1 10 + 0 10 chr1 10 + 0 10 1\n10\n"
    monkeypatch.setitem(chain, "sha256", hashlib.sha256(good).hexdigest())
    _serve(downloader, monkeypatch, good)

    downloader.download_genomes(only={"hg19_to_hg38_chain"})

    assert Path(chain["gz_path"]).read_bytes() == good
    assert not Path(other["gz_path"]).exists()
    assert not (tmp_path / ".download_complete").exists()
    assert downloader.download_status["in_progress"] is False


def test_pharmcats_reference_is_what_must_be_staged_to_start(
    downloader, tmp_path, monkeypatch
):
    monkeypatch.setattr(downloader, "REFERENCE_DIR", str(tmp_path))
    pharmcat = next(g for g in downloader.GENOMES if g["name"] == "pharmcat_grch38")
    monkeypatch.setitem(pharmcat, "fasta_path", str(tmp_path / "reference.fna.bgz"))
    assert downloader.needed_to_start() == {"pharmcat_grch38"}
    (tmp_path / "reference.fna.bgz").write_bytes(b"x")
    (tmp_path / "reference.fna.bgz.fai").write_bytes(b"x")
    assert downloader.needed_to_start() == set()


def test_what_pharmcat_needs_is_tried_again_until_it_is_staged(downloader, monkeypatch):
    """One failed fetch left the stack waiting on nothing: PharmCAT waits for its
    GRCh38, the app for PharmCAT, and the run that fetched it had ended."""
    staged = iter(
        [{"pharmcat_grch38"}, {"pharmcat_grch38"}, {"pharmcat_grch38"}, set()]
    )
    state = {"needed": next(staged)}
    runs, sleeps = [], []

    def needed():
        return state["needed"]

    def run(only=None):
        runs.append(set(only))
        state["needed"] = next(staged)
        return True

    monkeypatch.setattr(downloader, "needed_to_start", needed)
    monkeypatch.setattr(downloader, "download_genomes", run)
    monkeypatch.setattr(downloader.time, "sleep", sleeps.append)

    downloader.keep_fetching_needed(first_delay=0)

    assert runs == [{"pharmcat_grch38"}] * 3
    first = downloader.NEEDED_RETRY_SECONDS
    assert sleeps == [0, first, first * 3]


def test_a_fetch_that_keeps_failing_is_given_up_after_a_few_rounds(
    downloader, monkeypatch
):
    """A proxy that rewrites downloads fails the pin every time: unbounded, each round
    fetched 883 MB three times, on a link whose operator turned downloads off."""
    runs = []
    monkeypatch.setattr(downloader, "needed_to_start", lambda: {"pharmcat_grch38"})
    monkeypatch.setattr(
        downloader, "download_genomes", lambda only=None: runs.append(only) or True
    )
    monkeypatch.setattr(downloader.time, "sleep", lambda s: None)

    downloader.keep_fetching_needed(first_delay=0)

    assert len(runs) == downloader.NEEDED_ROUNDS


def test_a_full_run_holding_the_lock_does_not_use_up_the_rounds(
    downloader, monkeypatch
):
    """On a slow link the full run spends hours on the genomes: each retry then found
    the lock held, and counted as a round, all five were gone before one ran."""
    calls = []
    busy = iter([False] * 20 + [True] * 10)
    monkeypatch.setattr(downloader, "needed_to_start", lambda: {"pharmcat_grch38"})
    monkeypatch.setattr(
        downloader, "download_genomes", lambda only=None: calls.append(1) or next(busy)
    )
    monkeypatch.setattr(downloader.time, "sleep", lambda s: None)

    downloader.keep_fetching_needed(first_delay=0)

    assert len(calls) == 20 + downloader.NEEDED_ROUNDS
