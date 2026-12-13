"""Every way a job fails puts its reason where the page reads it.

The page prints the first failed step's own error (JobService.get_job_progress). The
failures a service reports arrive that way, and a restart's does since #327. Six other
paths in the upload router marked the job failed and wrote the reason to the job's log
only: Nextflow's own failure, a crash in report generation, the wait deadline, an
error while waiting, a run that never started, and the background task's catch-all.
The page then said "Workflow ended: failed" and nothing else, and the to-do said so:
"Still silent: a job that fails with no step marked failed."

All of them now go through record_job_failure. It puts the reason on the step it
stopped and on the job, before the job is marked failed, because that update is what
the page is sent.
"""

from __future__ import annotations

import ast
import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.api.routes.upload_router as ur
from app.api.db import Job, JobStep
from app.api.models import JobStatus, StepStatus
from app.services.job_service import JobService

REPO = Path(__file__).resolve().parents[1]
JOB_ID = "11111111-2222-3333-4444-555555555555"
NEXTFLOW_URL = "http://nextflow:5055"
JOB_KEY = f"patient-1_{JOB_ID}"
OUTDIR = f"/data/reports/patient-1/{JOB_ID}"


class _FakeJobService:
    """Records every write in order, so "before the job is failed" can be checked."""

    def __init__(self, steps=(), status="running"):
        self.job = SimpleNamespace(id=JOB_ID, status=status, job_metadata={"k": "v"})
        self.steps = [
            SimpleNamespace(step_name=name, step_order=order, status=state)
            for order, (name, state) in enumerate(steps, start=1)
        ]
        self.events = []

    def get_job(self, job_id):
        return self.job

    def get_job_steps(self, job_id):
        return list(self.steps)

    def update_job(self, job_id, update):
        self.events.append(("job", update))
        return self.job

    def update_job_step(self, job_id, step_name, update):
        self.events.append(("step", step_name, update))

    def log_job_event(self, job_id, log_data):
        self.events.append(("log", log_data))

    def step_updates(self):
        return [(e[1], e[2]) for e in self.events if e[0] == "step"]

    def job_updates(self):
        return [e[1] for e in self.events if e[0] == "job"]


@pytest.fixture
def stopped(monkeypatch):
    calls = []

    async def _stop(job_service, job_id):
        calls.append(job_id)

    monkeypatch.setattr(ur, "stop_job_work", _stop)
    return calls


def _guarded(coro, seconds=10.0):
    async def _main():
        return await asyncio.wait_for(coro, timeout=seconds)

    return asyncio.run(_main())


# --- record_job_failure ------------------------------------------------------------


def test_the_running_step_carries_the_reason_before_the_job_is_failed():
    service = _FakeJobService(
        steps=[
            ("header_analysis", StepStatus.COMPLETED),
            ("pypgx_analysis", StepStatus.RUNNING),
            ("mtdna_analysis", StepStatus.RUNNING),
            ("pharmcat_analysis", StepStatus.PENDING),
        ]
    )

    ur.record_job_failure(service, JOB_ID, "Nextflow job failed: boom")

    assert [name for name, _ in service.step_updates()] == [
        "pypgx_analysis",
        "mtdna_analysis",
    ]
    for _, update in service.step_updates():
        assert update.status == StepStatus.FAILED
        assert update.error_details == {"error": "Nextflow job failed: boom"}
    (job_update,) = service.job_updates()
    assert job_update.status == JobStatus.FAILED
    # The job keeps what its metadata held, and gains the reason.
    assert job_update.metadata == {
        "k": "v",
        "failure_reason": "Nextflow job failed: boom",
    }
    kinds = [e[0] for e in service.events]
    assert kinds.index("job") > max(i for i, k in enumerate(kinds) if k == "step")
    (log,) = [e[1] for e in service.events if e[0] == "log"]
    assert log.message == "Nextflow job failed: boom"
    assert str(getattr(log.log_level, "value", log.log_level)).lower() == "error"


def test_a_step_a_service_already_failed_keeps_its_own_words():
    service = _FakeJobService(
        steps=[
            ("mtdna_analysis", StepStatus.FAILED),
            ("pypgx_analysis", StepStatus.RUNNING),
        ]
    )

    ur.record_job_failure(service, JOB_ID, "Nextflow job failed: stdout: ...")

    assert service.step_updates() == []
    assert service.job_updates()[0].status == JobStatus.FAILED


def test_a_named_step_is_the_one_marked():
    service = _FakeJobService(
        steps=[
            ("pharmcat_analysis", StepStatus.COMPLETED),
            ("report_generation", StepStatus.RUNNING),
        ]
    )

    ur.record_job_failure(
        service, JOB_ID, "Report generation failed: x", step_name="report_generation"
    )

    assert [name for name, _ in service.step_updates()] == ["report_generation"]


def test_between_steps_the_next_one_due_carries_it():
    service = _FakeJobService(
        steps=[
            ("header_analysis", StepStatus.COMPLETED),
            ("pharmcat_analysis", StepStatus.PENDING),
            ("report_generation", StepStatus.PENDING),
        ]
    )

    ur.record_job_failure(service, JOB_ID, "Error waiting for completion: x")

    assert [name for name, _ in service.step_updates()] == ["pharmcat_analysis"]


def test_a_job_with_no_steps_still_records_its_reason():
    service = _FakeJobService()

    ur.record_job_failure(service, JOB_ID, "Nextflow execution failed: refused")

    assert service.step_updates() == []
    assert service.job_updates()[0].metadata["failure_reason"] == (
        "Nextflow execution failed: refused"
    )


def test_a_job_whose_steps_cannot_be_read_is_still_failed_with_its_reason():
    """Recording a failure must not fail: it runs in except blocks, and a raise
    there left the job running."""
    service = _FakeJobService(steps=[("pypgx_analysis", StepStatus.RUNNING)])

    def _unreadable(job_id):
        raise RuntimeError("connection reset")

    service.get_job_steps = _unreadable

    ur.record_job_failure(service, JOB_ID, "Report generation failed: x")

    (job_update,) = service.job_updates()
    assert job_update.status == JobStatus.FAILED
    assert job_update.metadata["failure_reason"] == "Report generation failed: x"


# --- the paths that used to stay silent --------------------------------------------


def test_nextflows_own_failure_reaches_the_step(monkeypatch, stopped):
    service = _FakeJobService(
        steps=[
            ("header_analysis", StepStatus.COMPLETED),
            ("pypgx_bam2vcf", StepStatus.RUNNING),
        ]
    )
    body = {"status": "failed", "error": "stdout:\nERROR ~ No such file: x.bam"}
    monkeypatch.setattr(
        ur.requests,
        "get",
        lambda url, timeout=None: SimpleNamespace(status_code=200, json=lambda: body),
    )

    _guarded(
        ur.wait_for_nextflow_completion(service, JOB_ID, NEXTFLOW_URL, JOB_KEY, OUTDIR)
    )

    assert stopped == [JOB_ID]
    ((name, update),) = service.step_updates()
    assert name == "pypgx_bam2vcf"
    assert update.error_details["error"] == (
        "Nextflow job failed: stdout:\nERROR ~ No such file: x.bam"
    )


def test_a_report_generation_crash_reaches_its_step(monkeypatch, tmp_path):
    service = _FakeJobService(
        steps=[
            ("pharmcat_analysis", StepStatus.COMPLETED),
            ("report_generation", StepStatus.RUNNING),
        ]
    )
    calls = {"get_job": 0}
    real_get_job = service.get_job

    def _first_read_fails(job_id):
        calls["get_job"] += 1
        if calls["get_job"] == 1:
            raise RuntimeError("WeasyPrint ran out of memory")
        return real_get_job(job_id)

    monkeypatch.setattr(service, "get_job", _first_read_fails)
    monkeypatch.setattr(
        "app.api.db.SessionLocal", lambda: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(ur, "JobService", lambda db: service)

    ur._handle_final_stages_progression_sync(JOB_ID, str(tmp_path))

    ((name, update),) = service.step_updates()
    assert name == "report_generation"
    assert update.error_details["error"] == (
        "Report generation failed: WeasyPrint ran out of memory"
    )


def test_no_path_in_the_upload_router_fails_a_job_without_its_reason():
    """A job is marked failed in two places only: record_job_failure, and header
    analysis, which first marks its own step failed with the error."""
    source = (REPO / "app" / "api" / "routes" / "upload_router.py").read_text()
    owners = set()
    for func in ast.walk(ast.parse(source)):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "JobUpdate"
                and any(
                    kw.arg == "status" and ast.unparse(kw.value) == "JobStatus.FAILED"
                    for kw in node.keywords
                )
            ):
                owners.add(func.name)
    assert owners == {"record_job_failure", "process_file_nextflow_background"}


# --- what the page is sent ---------------------------------------------------------


def _job(db_session, steps):
    job_id = uuid.uuid4()
    db_session.add(
        Job(
            id=job_id,
            name="every-failure",
            status="running",
            job_metadata={"patient_id": "p"},
            total_steps=len(steps),
            completed_steps=0,
        )
    )
    for order, (name, state) in enumerate(steps, start=1):
        db_session.add(
            JobStep(
                job_id=job_id,
                step_name=name,
                step_order=order,
                status=state,
                output_data={},
                error_details={},
            )
        )
    db_session.commit()
    return job_id


def test_the_progress_response_carries_the_reason(db_session):
    job_id = _job(
        db_session, [("header_analysis", "completed"), ("pypgx_analysis", "running")]
    )
    service = JobService(db_session)

    ur.record_job_failure(service, str(job_id), "Nextflow job failed: boom")
    progress = service.get_job_progress(str(job_id))

    assert progress.status == JobStatus.FAILED
    assert progress.error == "Nextflow job failed: boom"
    assert progress.current_step == "pypgx_analysis"


def test_a_job_with_no_steps_is_sent_its_reason_too(db_session):
    job_id = _job(db_session, [])
    service = JobService(db_session)

    ur.record_job_failure(service, str(job_id), "Nextflow execution failed: refused")
    progress = service.get_job_progress(str(job_id))

    assert progress.error == "Nextflow execution failed: refused"
    assert progress.message == "Nextflow execution failed: refused"
