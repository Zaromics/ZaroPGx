"""The interactive report is handed every provenance paragraph the others get.

create_interactive_html_report takes each paragraph as its own keyword, defaulting
to None, and a None renders as nothing. So a paragraph the call leaves out does not
fail; it is just missing from that one report. array_provenance was: since 0.4.3
the PDF and HTML reports of a 23andMe or AncestryDNA run said what the chip
carried and the interactive report said nothing (found on a full-stack run of a
MyHeritage zip, 2026-12-07).
"""

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "app" / "reports" / "generator.py"


def _tree():
    return ast.parse(SOURCE.read_text(encoding="utf-8"))


def _provenance_parameters(tree) -> set:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "create_interactive_html_report"
        ):
            args = node.args.args + node.args.kwonlyargs
            return {a.arg for a in args if a.arg.endswith("_provenance")}
    raise AssertionError("create_interactive_html_report is gone")


def _calls(tree):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None))
        == "create_interactive_html_report"
    ]


def test_every_call_passes_every_provenance_paragraph():
    tree = _tree()
    wanted = _provenance_parameters(tree)
    assert {"array_provenance", "gvcf_provenance", "liftover_provenance"} <= wanted
    calls = _calls(tree)
    assert calls, "nothing calls create_interactive_html_report"
    for call in calls:
        passed = {k.arg for k in call.keywords}
        assert wanted <= passed, (call.lineno, sorted(wanted - passed))
