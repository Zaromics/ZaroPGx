"""LOG_LEVEL decides what the app logs, and its lines carry the format main.py sets.

main.py read LOG_LEVEL and then forced the ``app`` logger to DEBUG, so with
LOG_LEVEL=INFO (.env.production) every debug line still printed. Its basicConfig never
applied either: five modules main imports first each called basicConfig(level=INFO),
and the first call wins, so the app's lines had no timestamp. generator.py set the
``weasyprint`` logger to DEBUG with a handler of its own while it still propagated,
so WeasyPrint's lines printed twice.

Run in a subprocess: importing app.main configures the process's logging.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

_PROBE = """
import json, logging
import app.main
root = logging.getLogger()
print(json.dumps({
    "root": logging.getLevelName(root.level),
    "formats": [h.formatter._fmt if h.formatter else None for h in root.handlers],
    "levels": {
        name: logging.getLevelName(logging.getLogger(name).getEffectiveLevel())
        for name in ("app", "app.reports.generator", "app.api.routes.upload_router")
    },
    # WeasyPrint's own NullHandler prints nothing.
    "weasyprint_handlers": sum(
        not isinstance(h, logging.NullHandler)
        for h in logging.getLogger("weasyprint").handlers
    ),
    "weasyprint_level": logging.getLevelName(
        logging.getLogger("weasyprint").getEffectiveLevel()
    ),
}))
"""


def _logging_after_import(level):
    env = dict(os.environ, LOG_LEVEL=level)
    env.setdefault("DATABASE_URL", "postgresql+psycopg://x:x@127.0.0.1:1/x")
    out = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("level", ["INFO", "WARNING", "DEBUG"])
def test_the_apps_loggers_follow_log_level(level):
    seen = _logging_after_import(level)
    assert seen["root"] == level
    assert set(seen["levels"].values()) == {level}


def test_the_apps_lines_carry_main_pys_format():
    seen = _logging_after_import("INFO")
    assert seen["formats"] == ["%(asctime)s - %(name)s - %(levelname)s - %(message)s"]


def test_weasyprint_logs_once_at_the_apps_level():
    seen = _logging_after_import("INFO")
    assert seen["weasyprint_handlers"] == 0
    assert seen["weasyprint_level"] == "INFO"
