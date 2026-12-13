"""The processing log says each thing once, without the plumbing.

Watched on a CRAM job on 0.4.6: "Step pharmcat_analysis: running" printed four times,
once per message the step sent while it ran; a "Container: <service>" line under every
step; each step's start said twice, by its step message and by a log line the service
sent right after it ("Starting PharmCAT pipeline" / "Starting PharmCAT pipeline"); and
the end said three times, the server's "Workflow completed successfully with reports
generated" after the page's own two lines.

The page's monitorProgress and addLogMessage run here in Node, with the real
WorkflowMonitor, as tests/test_ui_job_end_without_socket.py runs them.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_ui_job_end_without_socket import JOB, run, status

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "app" / "templates" / "index.html"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")


def _step(name, state, message=None, **extra):
    data = {
        "job_id": JOB,
        "step_name": name,
        "status": state,
        "container_name": "pharmcat",
        **extra,
    }
    if message:
        data["message"] = message
    return f"socket().receive('step_update', {json.dumps(data)});"


def _log(message, step_name=None, level="info"):
    data = {"message": message, "log_level": level, "step_name": step_name}
    return f"socket().receive('log_update', {json.dumps(data)});"


@needs_node
def test_a_step_is_headed_once_per_state_with_its_duration_and_no_container():
    shown = run(
        _step("pharmcat_analysis", "running", "Starting PharmCAT analysis")
        + _step("pharmcat_analysis", "running", "Executing PharmCAT pipeline")
        + _step(
            "pharmcat_analysis", "running", "PharmCAT completed, processing results"
        )
        + _step(
            "pharmcat_analysis",
            "completed",
            "PharmCAT analysis completed successfully",
            duration_seconds=3,
        )
    )
    lines = [m for m, _ in shown["log"]]

    assert lines.count("Step pharmcat_analysis: running") == 1, lines
    assert "Step pharmcat_analysis: completed (3s)" in lines, lines
    assert not any("Container:" in m or "Duration:" in m for m in lines), lines
    # Every message the step sent is still there, in order.
    said = [m.strip() for m in lines if m.startswith("  ")]
    assert said == [
        "Starting PharmCAT analysis",
        "Executing PharmCAT pipeline",
        "PharmCAT completed, processing results",
        "PharmCAT analysis completed successfully",
    ]


@needs_node
def test_the_servers_completion_line_is_left_to_the_page():
    shown = run(
        _log("Generating final reports from Nextflow output", "report_generation")
        + _log(
            "Workflow completed successfully with reports generated",
            "workflow_completion",
        )
        + f"socket().receive('job_update', {json.dumps(status('running', 99))});"
    )
    lines = [m for m, _ in shown["log"]]

    assert "Generating final reports from Nextflow output" in lines
    assert "Workflow completed successfully with reports generated" not in lines


def _add_log_message_source() -> str:
    """The page's addLogMessage, with the list it remembers recent lines in."""
    html = TEMPLATE.read_text(encoding="utf-8")
    start = html.index("const recentLogLines = [];")
    end = html.index("};", html.index("window.addLogMessage = function(", start)) + 2
    return html[start:end]


@needs_node
def test_a_line_said_again_straight_away_is_printed_once():
    script = (
        """
const entries = [];
const logMessages = {appendChild: (e) => entries.push(e.textContent), scrollTop: 0,
                     scrollHeight: 0};
globalThis.document = {createElement: () => ({})};
globalThis.window = {};
"""
        + _add_log_message_source()
        + """
for (const m of ["Step pharmcat_analysis: running", "  Starting PharmCAT pipeline",
                 "Starting PharmCAT pipeline", "  Executing PharmCAT pipeline",
                 "Executing PharmCAT pipeline", "Step pharmcat_analysis: completed (3s)"]) {
  window.addLogMessage(m);
}
for (let i = 0; i < 8; i++) window.addLogMessage(`filler ${i}`);
window.addLogMessage("Starting PharmCAT pipeline");
process.stdout.write(JSON.stringify(entries.map((t) => t.replace(/^\\[[^\\]]*\\] /, ""))));
"""
    )
    done = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    entries = json.loads(done.stdout)

    assert entries[:4] == [
        "Step pharmcat_analysis: running",
        "  Starting PharmCAT pipeline",
        "  Executing PharmCAT pipeline",
        "Step pharmcat_analysis: completed (3s)",
    ]
    # Said again long after, it is news again.
    assert entries[-1] == "Starting PharmCAT pipeline"


def test_the_services_no_longer_say_a_step_has_started_twice():
    """Each service's start_step was followed by a log line saying the same thing,
    naming the file by its internal name, and every received file was announced as
    "File uploaded" (it is the service receiving it from the pipeline)."""
    for path in (
        "docker/gatk-api/gatk_api.py",
        "docker/pypgx/pypgx_wrapper.py",
        "docker/pharmcat/pharmcat.py",
    ):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "File uploaded:" not in source, path
        assert 'with PharmCAT", {' not in source and 'with PyPGx", {' not in source
        for line in source.splitlines():
            if "start_step(" in line:
                assert "filename}" not in line and "{name}" not in line, line
