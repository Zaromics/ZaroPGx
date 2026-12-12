"""The app's startup work runs from a lifespan, not FastAPI's deprecated
@app.on_event, and in the order it always ran: the docs build, then the database
and service checks."""

from __future__ import annotations

import ast
from pathlib import Path

from fastapi.testclient import TestClient

MAIN = Path(__file__).resolve().parents[1] / "app" / "main.py"


def test_main_registers_its_hooks_in_order_and_uses_no_on_event():
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    appended = [
        node.args[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "STARTUP_HOOKS"
    ]
    assert appended == [
        "ensure_docs_built_on_start",
        "startup_event",
        "resume_unfinished_jobs_on_start",
    ]
    assert "on_event(" not in MAIN.read_text(encoding="utf-8")


def test_the_lifespan_runs_each_hook_once_in_order(monkeypatch):
    from app import main as app_main

    ran = []

    async def first():
        ran.append("first")

    async def second():
        ran.append("second")

    monkeypatch.setattr(app_main, "STARTUP_HOOKS", [first, second])
    with TestClient(app_main.app):
        assert ran == ["first", "second"]
    assert ran == ["first", "second"]
