"""/variant-call answers its own 4xx as raised, and fails the job step once.

Its handler ended in a bare ``except Exception``. HTTPException is an Exception, so
every 400 the endpoint raised itself came back as ``500 {"detail": "400: ..."}``, and
a 400 that had already called ``fail_step`` (unsupported format) called it a second
time as "Unexpected error". The other endpoints re-raise HTTPException ahead of the
catch-all; this one now does too.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
GATK_API_SOURCE = REPO_ROOT / "docker" / "gatk-api" / "gatk_api.py"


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
    root = tmp_path_factory.mktemp("gatk_api_4xx")
    before_handlers = list(logging.root.handlers)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATA_DIR", str(root / "data"))
        mp.setenv("TMPDIR", str(root / "tmp"))
        mp.setenv("REFERENCE_DIR", str(root / "reference"))
        mp.setitem(sys.modules, "psutil", _fake_psutil())
        mp.setitem(sys.modules, "job_client", _fake_job_client())

        spec = importlib.util.spec_from_file_location(
            "zaropgx_gatk_api_4xx_under_test", GATK_API_SOURCE
        )
        module = importlib.util.module_from_spec(spec)
        mp.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        yield module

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
    path = Path(gatk_api.REFERENCE_PATHS["hg38"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(">chr1\nACGTACGTACGT\n", encoding="utf-8")
    return path


@pytest.fixture()
def failed_steps(gatk_api, monkeypatch):
    """A JobClient that records fail_step calls instead of reaching a job server."""
    calls = []

    class RecordingJobClient:
        def __init__(self, *args, **kwargs):
            pass

        async def is_job_cancelled(self):
            return False

        async def start_step(self, *args, **kwargs):
            return None

        async def fail_step(self, message, *args, **kwargs):
            calls.append(message)

    monkeypatch.setattr(gatk_api, "JobClient", RecordingJobClient)
    return calls


def test_an_unknown_reference_is_a_400_not_a_500(client, reference_fasta):
    resp = client.post(
        "/variant-call",
        files={"file": ("sample.vcf", b"##fileformat=VCFv4.2\n", "text/plain")},
        data={"reference_genome": "bogus"},
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Unsupported reference genome: bogus"


def test_an_unsupported_format_is_a_400_and_fails_the_step_once(
    client, reference_fasta, failed_steps
):
    resp = client.post(
        "/variant-call",
        files={"file": ("sample.txt", b"not a sequence file\n", "text/plain")},
        data={"reference_genome": "hg38", "job_id": "42"},
    )

    assert resp.status_code == 400, resp.text
    # stored_extension() keeps only the extensions it knows, so the name is empty.
    assert resp.json()["detail"].startswith("Unsupported file format:")
    assert len(failed_steps) == 1, failed_steps
    assert failed_steps[0].startswith("Unsupported file format:")
