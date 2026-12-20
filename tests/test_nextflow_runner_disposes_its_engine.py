"""The Nextflow runner's /run releases the database engine it makes for its one query.

/run asks the jobs table whether the job was cancelled before it starts Nextflow.
It made a new SQLAlchemy engine for that on every call and never disposed of it, so
each run left an engine whose pooled connection stayed open until garbage collection
reached it.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

RUNNER_PATH = Path(__file__).resolve().parents[1] / "docker" / "nextflow" / "runner.py"


def _load_runner():
    name = "zaropgx_nextflow_runner"
    if name in sys.modules:
        return sys.modules[name]
    os.environ.setdefault(
        "NEXTFLOW_PROGRESS_LOG",
        str(Path(tempfile.gettempdir()) / "zaropgx_nextflow_progress_test.log"),
    )
    spec = importlib.util.spec_from_file_location(name, RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


class _Engine:
    def __init__(self):
        self.disposed = 0

    def dispose(self):
        self.disposed += 1


@pytest.fixture()
def engines(monkeypatch):
    """Every engine /run makes; its one query answers with `status` (or raises)."""
    made = []
    answer = {"status": "running"}

    def create_engine(url, **kwargs):
        made.append(_Engine())
        return made[-1]

    class Session:
        def __init__(self, engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, query, params):
            if isinstance(answer["status"], Exception):
                raise answer["status"]
            row = (answer["status"],)
            return type("Result", (), {"fetchone": lambda self: row})()

    monkeypatch.setenv("DB_PASSWORD", "test-only")
    monkeypatch.setattr(runner, "create_engine", create_engine)
    monkeypatch.setattr(runner, "Session", Session)
    monkeypatch.setattr(runner, "run_nextflow_job", lambda *a, **k: None)
    monkeypatch.setattr(runner, "running_jobs", {})
    return made, answer


def _run(client, job_id):
    return client.post(
        "/run",
        json={
            "input": "/data/uploads/x.vcf",
            "input_type": "vcf",
            "patient_id": "p1",
            "job_id": job_id,
        },
    )


@pytest.mark.parametrize(
    "status", ["running", "cancelled", RuntimeError("db went away")]
)
def test_every_engine_run_makes_is_disposed(engines, status):
    made, answer = engines
    answer["status"] = status
    client = TestClient(runner.app)

    for n in range(3):
        assert _run(client, f"job-{n}").status_code == 200

    assert made, "the cancellation check made no engine"
    assert [e.disposed for e in made] == [1] * len(made)
