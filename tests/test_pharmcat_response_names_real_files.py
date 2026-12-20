"""The pharmcat sidecar's /genotype response links only files it wrote, where it wrote
them; it writes PharmCAT's report JSON once; /health and /status do not list /data.

Before: the files went to REPORT_DIR/<patient_id>/<job_id>/<job_id>_* but every URL
said /reports/<patient_id>/<patient_id>_*, a directory and a stem that do not exist,
so app/pharmcat/pharmcat_client.py's look-up of the JSON and TSV by URL never found
them; three URLs named the app's own PDF and HTML reports, which this service never
writes. report.json was written three times over (_pgx_pharmcat.json,
_raw_report.json, _pgx_report.json). /health and /status returned
os.listdir(DATA_DIR), which also made /health a 500 when DATA_DIR was missing.
"""

from __future__ import annotations

import importlib.util
import logging
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]
SIDECAR = REPO / "docker" / "pharmcat" / "pharmcat.py"
ASSUME_REF_LIB = REPO / "app" / "utils"

VCF = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr10,length=133797422>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE\n"
    "chr10\t94781859\t.\tG\tA\t.\tPASS\t.\tGT\t0/1\n"
)

JOB_ID = "11111111-2222-3333-4444-555555555555"

# The keys app/pharmcat/pharmcat_client.py reads a file by, and what each must name.
READ_BY_THE_APP = {
    "pharmcat_json_report_url": "_pgx_pharmcat.json",
    "json_report_url": "_pgx_pharmcat.json",
    "raw_report_url": "_pgx_pharmcat.json",
    "pharmcat_tsv_report_url": "_pgx_pharmcat.tsv",
    "tsv_report_url": "_pgx_pharmcat.tsv",
    "pharmcat_html_report_url": "_pgx_pharmcat.html",
}

# The app's own reports: generate_report writes and links them, not this service.
NOT_WRITTEN_HERE = ("pdf_report_url", "html_report_url", "interactive_html_report_url")


def _fake_psutil():
    module = types.ModuleType("psutil")
    module.virtual_memory = lambda: types.SimpleNamespace(
        total=16 * 1024**3, available=8 * 1024**3, used=8 * 1024**3, percent=50.0
    )
    module.cpu_percent = lambda *a, **k: 1.0
    module.disk_usage = lambda path: types.SimpleNamespace(percent=10.0)
    module.Process = lambda *a, **k: types.SimpleNamespace(terminate=lambda: None)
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
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("pharmcat_urls_home")


@pytest.fixture(scope="module")
def pharmcat(home):
    before = list(logging.root.handlers)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATA_DIR", str(home / "data"))
        mp.setenv("TMPDIR", str(home / "tmp"))
        mp.setenv("TEMP_DIR", str(home / "pharmcat_temp"))
        mp.setenv("REPORT_DIR", str(home / "reports"))
        mp.setenv("PHARMCAT_PROGRESS_LOG", str(home / "pharmcat_progress.log"))
        (home / "data").mkdir()
        mp.syspath_prepend(str(ASSUME_REF_LIB))
        mp.setitem(sys.modules, "psutil", _fake_psutil())
        mp.setitem(sys.modules, "job_client", _fake_job_client())
        spec = importlib.util.spec_from_file_location(
            "zaropgx_pharmcat_urls_test", SIDECAR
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


class _PharmCAT:
    """Stands in for pharmcat_pipeline: writes the files PharmCAT 3 writes, exits 0."""

    def __init__(self, cmd, cwd=None, **kwargs):
        self.pid, self.returncode = 4242, None
        self._cmd, self._cwd = cmd, cwd

    @property
    def stdout(self):
        base = Path(self._cmd[-1]).name.split(".vcf")[0]
        Path(self._cwd, f"{base}.report.json").write_text('{"genes": {}, "drugs": {}}')
        Path(self._cwd, f"{base}.report.html").write_text("<html></html>")
        Path(self._cwd, f"{base}.report.tsv").write_text(
            "PharmCAT 3.4.0\nGene\tDiplotype\n"
        )
        yield "done\n"

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def kill(self):
        self.returncode = -9


@pytest.fixture()
def client(pharmcat, monkeypatch):
    real_popen = subprocess.Popen

    def popen(cmd, *args, **kwargs):
        if cmd and cmd[0] == "pharmcat_pipeline":
            return _PharmCAT(cmd, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(pharmcat.subprocess, "Popen", popen)
    monkeypatch.setattr(pharmcat, "_tool_versions", {"pharmcat": "3.4.0", "java": "21"})
    return TestClient(pharmcat.app)


def _genotype(client, **form):
    resp = client.post(
        "/genotype", files={"file": ("in.vcf", VCF, "text/plain")}, data=form
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _served(home, url):
    assert url.startswith("/reports/"), url
    return home / "reports" / url[len("/reports/") :]


@pytest.mark.parametrize(
    "form, stem",
    [
        ({"patient_id": "p1", "job_id": JOB_ID}, JOB_ID),
        ({"patient_id": "p2"}, "p2"),
    ],
    ids=["patient-and-job", "patient-only"],
)
def test_every_url_names_a_file_the_run_wrote(client, home, form, stem):
    data = _genotype(client, **form)

    for key, suffix in READ_BY_THE_APP.items():
        path = _served(home, data[key])
        assert path.name == f"{stem}{suffix}", (key, data[key])
        assert path.is_file(), (key, data[key])


def test_no_url_names_a_report_this_service_does_not_write(client):
    data = _genotype(client, patient_id="p3", job_id=JOB_ID)

    for key in NOT_WRITTEN_HERE:
        assert key not in data, (key, data.get(key))


def test_the_report_json_is_written_once(client, home):
    _genotype(client, patient_id="p4", job_id=JOB_ID)

    written = sorted(p.name for p in (home / "reports" / "p4" / JOB_ID).glob("*.json"))
    assert written == [f"{JOB_ID}_pgx_pharmcat.json"]


def test_health_and_status_do_not_list_the_data_directory(client, pharmcat):
    for route in ("/health", "/status"):
        body = client.get(route).json()
        assert "data_dir_contents" not in body, route


def test_health_answers_without_a_data_directory(client, pharmcat, monkeypatch, home):
    monkeypatch.setattr(pharmcat, "DATA_DIR", str(home / "absent"))

    resp = client.get("/health")

    assert resp.status_code == 200
    assert resp.json()["data_dir_exists"] is False
