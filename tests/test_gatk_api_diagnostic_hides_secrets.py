"""gatk-api's /diagnostic does not return a variable that may hold a secret.

Its filter dropped a variable only when the whole lower-cased name was exactly
"password", "secret", "key" or "token", so DB_PASSWORD, JWT_SECRET_KEY and the rest
came back in "environment_variables". Now any name containing PASSWORD, SECRET, KEY,
TOKEN or CREDENTIAL (any case) is left out, and DATABASE_URL, which carries the
database password inside it.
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
    memory = types.SimpleNamespace(total=16 * 1024**3, _asdict=lambda: {"total": 1})
    module.virtual_memory = lambda: memory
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
    root = tmp_path_factory.mktemp("gatk_api_diagnostic")
    before_handlers = list(logging.root.handlers)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATA_DIR", str(root / "data"))
        mp.setenv("TMPDIR", str(root / "tmp"))
        mp.setenv("REFERENCE_DIR", str(root / "reference"))
        mp.setitem(sys.modules, "psutil", _fake_psutil())
        mp.setitem(sys.modules, "job_client", _fake_job_client())

        spec = importlib.util.spec_from_file_location(
            "zaropgx_gatk_api_diagnostic_under_test", GATK_API_SOURCE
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


HIDDEN = {
    "DB_PASSWORD": "hidden-value-1",
    "POSTGRES_PASSWORD": "hidden-value-2",
    "JWT_SECRET_KEY": "hidden-value-3",
    "client_secret": "hidden-value-4",
    "API_KEY": "hidden-value-5",
    "ZAROPGX_ACCESS_TOKEN": "hidden-value-6",
    "Gcp_Credentials_File": "hidden-value-7",
    "DATABASE_URL": "postgresql+psycopg://u:hidden-value-8@db:5432/zaropgx_db",
    "database_url": "postgresql://u:hidden-value-9@db/x",
}

SHOWN = {"ZAROPGX_DIAGNOSTIC_PROBE": "visible", "DB_HOST": "db"}


def test_no_variable_that_may_hold_a_secret_is_returned(gatk_api, monkeypatch):
    for name, value in {**HIDDEN, **SHOWN}.items():
        monkeypatch.setenv(name, value)

    resp = TestClient(gatk_api.app).get("/diagnostic")

    assert resp.status_code == 200, resp.text
    env = resp.json()["system"]["environment_variables"]
    assert sorted(set(HIDDEN) & set(env)) == []
    for value in HIDDEN.values():
        assert value not in resp.text
    for name, value in SHOWN.items():
        assert env.get(name) == value
