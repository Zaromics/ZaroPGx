"""A job outlives a restart: resumed if its run survived, failed with a reason if not.

Two processes held a running job, each only in memory. The app's poll in
wait_for_nextflow_completion was the only thing watching the run, and the only thing
that started report generation when Nextflow finished. The Nextflow runner kept its
runs in a dict. Restart the app and nothing watched the job again; restart the runner
and it answered 404 for the run, which the poll ignored until its deadline. On
2026-11-20 a host reboot did both, and a job stayed `running` until it was cancelled
by hand two days later, blocking that night's upgrade.

Now the app resumes watching every unfinished job when it starts, and a runner that
no longer knows the run fails the job, naming the restart, in the step it stopped.
"""

import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.api.routes.upload_router as ur
from app.api.models import JobStatus, StepStatus

GUARD_SECONDS = 10.0
NEXTFLOW_URL = "http://nextflow:5055"
JOB_ID = "11111111-2222-3333-4444-555555555555"
PATIENT_ID = "patient-1"
JOB_KEY = f"{PATIENT_ID}_{JOB_ID}"
OUTDIR = f"/data/reports/{PATIENT_ID}/{JOB_ID}"


@pytest.fixture(autouse=True)
def _clear_wait_env(monkeypatch):
    monkeypatch.delenv("NEXTFLOW_MAX_WAIT_SECONDS", raising=False)


class _FakeJobService:
    def __init__(self, status="running", steps=()):
        self.job = SimpleNamespace(id=JOB_ID, status=status, job_metadata={})
        self.steps = [
            SimpleNamespace(step_name=name, step_order=order, status=state)
            for order, (name, state) in enumerate(steps, start=1)
        ]
        self.updates = []
        self.step_updates = []
        self.logs = []

    def get_job(self, job_id):
        return self.job

    def get_job_steps(self, job_id):
        return list(self.steps)

    def update_job(self, job_id, update):
        self.updates.append(update)
        return self.job

    def update_job_step(self, job_id, step_name, update):
        self.step_updates.append((step_name, update))

    def log_job_event(self, job_id, log_data):
        self.logs.append(log_data)

    def statuses(self):
        return [getattr(u, "status", None) for u in self.updates]


class _Status:
    def __init__(self, code, body=None):
        self.code = code
        self.body = body or {}
        self.calls = []

    def __call__(self, url, timeout=None):
        self.calls.append(url)
        return SimpleNamespace(status_code=self.code, json=lambda: self.body)


def _run_guarded(coro):
    async def _main():
        return await asyncio.wait_for(coro, timeout=GUARD_SECONDS)

    return asyncio.run(_main())


@pytest.fixture
def stopped(monkeypatch):
    calls = []

    async def _stop(job_service, job_id):
        calls.append(job_id)

    monkeypatch.setattr(ur, "stop_job_work", _stop)
    return calls


def test_a_run_the_runner_no_longer_knows_fails_the_job_naming_the_restart(
    monkeypatch, stopped
):
    service = _FakeJobService(
        steps=[
            ("header_analysis", StepStatus.COMPLETED),
            ("pypgx_analysis", StepStatus.RUNNING),
            ("pharmcat_analysis", StepStatus.PENDING),
        ]
    )
    status = _Status(404, {"detail": "Job not found"})
    monkeypatch.setattr(ur.requests, "get", status)

    _run_guarded(
        ur.wait_for_nextflow_completion(service, JOB_ID, NEXTFLOW_URL, JOB_KEY, OUTDIR)
    )

    assert status.calls == [f"{NEXTFLOW_URL}/status/{JOB_KEY}"]
    assert JobStatus.FAILED in service.statuses()
    assert stopped == [JOB_ID], "whatever is still working on it is stopped first"
    # The step that was running carries the reason, where the page reads it.
    assert [name for name, _ in service.step_updates] == ["pypgx_analysis"]
    update = service.step_updates[0][1]
    assert update.status == StepStatus.FAILED
    assert "restarted" in update.error_details["error"]
    assert any("restarted" in log.message for log in service.logs)


def test_between_steps_the_next_step_carries_the_reason(monkeypatch, stopped):
    service = _FakeJobService(
        steps=[
            ("header_analysis", StepStatus.COMPLETED),
            ("pharmcat_analysis", StepStatus.PENDING),
            ("report_generation", StepStatus.PENDING),
        ]
    )
    monkeypatch.setattr(ur.requests, "get", _Status(404))

    _run_guarded(
        ur.wait_for_nextflow_completion(service, JOB_ID, NEXTFLOW_URL, JOB_KEY, OUTDIR)
    )

    assert [name for name, _ in service.step_updates] == ["pharmcat_analysis"]
    assert JobStatus.FAILED in service.statuses()


@pytest.mark.parametrize("already", ["completed", "failed"])
def test_a_finished_job_is_left_alone(monkeypatch, stopped, already):
    service = _FakeJobService(status=already)
    monkeypatch.setattr(ur.requests, "get", _Status(404))

    _run_guarded(
        ur.wait_for_nextflow_completion(service, JOB_ID, NEXTFLOW_URL, JOB_KEY, OUTDIR)
    )

    assert service.updates == [] and service.step_updates == []
    assert stopped == []


def test_a_resumed_wait_keeps_the_deadline_the_run_started_with(monkeypatch, stopped):
    """Resuming does not grant a fresh window: the run's own start is the clock."""
    monkeypatch.setenv("NEXTFLOW_MAX_WAIT_SECONDS", "3600")
    service = _FakeJobService()
    status = _Status(200, {"status": "running", "message": "still going"})
    monkeypatch.setattr(ur.requests, "get", status)

    _run_guarded(
        ur.wait_for_nextflow_completion(
            service,
            JOB_ID,
            NEXTFLOW_URL,
            JOB_KEY,
            OUTDIR,
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
    )

    assert JobStatus.FAILED in service.statuses()
    assert status.calls == [], "past its deadline, it is failed without polling"
    assert any("deadline" in log.message.lower() for log in service.logs)


def test_every_unfinished_job_is_watched_again(monkeypatch):
    started = datetime(2026, 11, 19, 7, 46, tzinfo=timezone.utc)
    unfinished = [
        (JOB_ID, PATIENT_ID, started),
        ("99999999-2222-3333-4444-555555555555", "patient-2", None),
    ]
    monkeypatch.setattr(ur, "_unfinished_jobs", lambda: unfinished)
    watched = []

    async def _watch(job_id, patient_id, started_at):
        watched.append((job_id, patient_id, started_at))

    monkeypatch.setattr(ur, "_watch_resumed_job", _watch)

    async def _main():
        count = await ur.resume_unfinished_jobs()
        await asyncio.sleep(0)  # let the scheduled watchers run
        return count

    assert asyncio.run(_main()) == 2
    assert watched == unfinished


def test_a_resumed_job_is_watched_by_its_run_key(monkeypatch):
    seen = {}

    async def _wait(job_service, job_id, nextflow_url, job_key, outdir, **kw):
        seen.update(job_id=job_id, key=job_key, outdir=outdir, **kw)

    monkeypatch.setattr(ur, "wait_for_nextflow_completion", _wait)
    monkeypatch.setattr(ur, "_open_job_service", lambda: (_FakeJobService(), None))
    started = datetime(2026, 11, 19, 7, 46, tzinfo=timezone.utc)

    asyncio.run(ur._watch_resumed_job(JOB_ID, PATIENT_ID, started))

    assert seen == {
        "job_id": JOB_ID,
        "key": JOB_KEY,
        "outdir": OUTDIR,
        "started_at": started,
    }


def test_a_job_with_no_patient_cannot_be_found_and_is_failed(monkeypatch, stopped):
    service = _FakeJobService(steps=[("header_analysis", StepStatus.RUNNING)])
    monkeypatch.setattr(ur, "_open_job_service", lambda: (service, None))

    asyncio.run(ur._watch_resumed_job(JOB_ID, None, None))

    assert JobStatus.FAILED in service.statuses()
    assert [name for name, _ in service.step_updates] == ["header_analysis"]


def test_the_app_resumes_unfinished_jobs_when_it_starts():
    """After the startup that migrates the database, so the jobs table is current."""
    tree = ast.parse(
        (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text("utf-8")
    )
    hooks = [
        node.args[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and getattr(node.func.value, "id", None) == "STARTUP_HOOKS"
        and node.args
        and isinstance(node.args[0], ast.Name)
    ]
    assert "resume_unfinished_jobs_on_start" in hooks
    assert hooks.index("resume_unfinished_jobs_on_start") > hooks.index("startup_event")
