"""A gene PyPGx is stopped for taking too long says so, and after how long.

run_pypgx() gives each `pypgx run-ngs-pipeline` a fixed time, then kills it. The
killed process exits non-zero, so the result used to fall through to the generic
branch: {"success": False, "error": "PyPGx failed: <whatever stderr held>"} --
indistinguishable in pypgx_result.json from a gene PyPGx rejected.
"""

from __future__ import annotations

import importlib.util
import logging
import subprocess
import sys
import types
from pathlib import Path

import pytest

SOURCE = (
    Path(__file__).resolve().parent.parent / "docker" / "pypgx" / "pypgx_wrapper.py"
)


def _fake_psutil():
    module = types.ModuleType("psutil")
    module.virtual_memory = lambda: types.SimpleNamespace(
        total=16 * 1024**3, available=8 * 1024**3, used=8 * 1024**3, percent=50.0
    )
    module.Process = lambda *a, **k: types.SimpleNamespace()
    module.pid_exists = lambda pid: False
    module.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
    module.AccessDenied = type("AccessDenied", (Exception,), {})
    module.TimeoutExpired = type("TimeoutExpired", (Exception,), {})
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
def pypgx(tmp_path_factory):
    root = tmp_path_factory.mktemp("pypgx_timeout_home")
    before = list(logging.root.handlers)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATA_DIR", str(root / "data"))
        mp.setenv("TMPDIR", str(root / "tmp"))
        mp.setenv("REFERENCE_DIR", str(root / "reference"))
        mp.setenv("PYPGX_PROGRESS_LOG", str(root / "pypgx_progress.log"))
        mp.setitem(sys.modules, "psutil", _fake_psutil())
        mp.setitem(sys.modules, "job_client", _fake_job_client())
        spec = importlib.util.spec_from_file_location(
            "zaropgx_pypgx_timeout_test", SOURCE
        )
        module = importlib.util.module_from_spec(spec)
        mp.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        yield module
    for handler in list(logging.root.handlers):
        if handler not in before:
            logging.root.removeHandler(handler)
    for handler in getattr(module, "_log_handlers", []):
        handler.close()


@pytest.fixture()
def slow_pypgx(pypgx, monkeypatch):
    """A pypgx process that outlives its timeout and exits -9 once killed."""
    seen = {}

    class Popen:
        def __init__(self, cmd, **kwargs):
            self.pid, self.returncode, self.killed = 4242, None, False

        def communicate(self, timeout=None):
            if timeout is not None and not self.killed:
                seen["timeout"] = timeout
                raise subprocess.TimeoutExpired(["pypgx"], timeout)
            self.returncode = -9
            return "", "partial stderr\n"

        def kill(self):
            self.killed = True

    monkeypatch.setattr(pypgx.subprocess, "Popen", Popen)
    return seen


def test_a_gene_killed_for_time_says_it_timed_out_and_after_how_long(
    pypgx, slow_pypgx, tmp_path
):
    result = pypgx.run_pypgx(
        str(tmp_path / "in.vcf.gz"), str(tmp_path), "CYP2D6", "GRCh38"
    )

    assert result["success"] is False
    limit = slow_pypgx["timeout"]
    assert result["error"] == (
        f"PyPGx timed out on CYP2D6 after {limit} s and was stopped"
    )


def test_the_timeout_is_one_named_value(pypgx, slow_pypgx, tmp_path):
    pypgx.run_pypgx(str(tmp_path / "in.vcf.gz"), str(tmp_path), "CYP2D6", "GRCh38")

    assert slow_pypgx["timeout"] == pypgx.PYPGX_GENE_TIMEOUT_SECONDS
