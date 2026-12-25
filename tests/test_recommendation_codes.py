import importlib.util
import json
import logging
import zipfile
from pathlib import Path

import app.services.fhir.recommendation_codes as recommendation_codes
from app.services.fhir.recommendation_codes import (
    code_for,
    normalize_recommendation_text,
    plain_text_from_html,
)
from tests import compose_pins

REVIEWED = {
    "pharmcat_version": "3.5.1",
    "loinc_version": "2.83",
    "built": "2026-12-21",
    "entries": [
        {
            "text": "Select alternative drug not predominantly metabolized by CYP2D6 (i.e., granisetron).",
            "sha256": "unused-in-this-test",
            "status": "reviewed",
            "loinc": "LA26421-0",
            "display": "Consider alternative medication",
            "rationale": "The sentence says to select an alternative drug.",
            "recommendation_ids": ["PA166298292"],
        },
        {
            "text": "Avoid use",
            "sha256": "unused-in-this-test",
            "status": "rejected",
            "rationale": "Avoid is not the same instruction as consider an alternative.",
            "recommendation_ids": ["PA166297580"],
        },
    ],
}

_REVIEWED_ANSWER = {
    "code": "LA26421-0",
    "display": "Consider alternative medication",
}


def _refuses(table: dict) -> None:
    try:
        code_for("x", table)
    except ValueError:
        return
    raise AssertionError("invalid recommendation code entry accepted")


def test_the_key_collapses_whitespace_and_keeps_the_words():
    assert (
        normalize_recommendation_text(
            "  Initiate therapy with recommended starting dose. \n"
        )
        == "Initiate therapy with recommended starting dose."
    )


def test_html_becomes_the_plain_sentence_the_report_carries():
    with open("tests/fixtures/recommendation_html.html", encoding="utf-8") as handle:
        html = handle.read()
    assert plain_text_from_html(html) == (
        '"May alter systemic concentrations." Monitor.'
    )


def _shipped_entries():
    return json.loads(recommendation_codes.TABLE.read_text(encoding="utf-8"))["entries"]


def test_a_sentence_in_pharmcats_list_markup_still_finds_its_row():
    """PharmCAT deletes only <p> and </p> from the guidance it writes into its report
    (it keeps <ol>, <ul>, <li>, <br/>), and the map's keys were built with every tag
    stripped. DPWG's simvastatin sentence for SLCO1B1 is a list in the jar."""
    statin = next(
        e for e in _shipped_entries() if "PA166299084" in e["recommendation_ids"]
    )
    first, rest = statin["text"].split(". ", 1)
    as_pharmcat_writes_it = f"<ol>\n<li>{first}.\n{rest}</li>\n</ol>"
    assert code_for(as_pharmcat_writes_it) == _REVIEWED_ANSWER


def test_an_escaped_angle_bracket_is_text_not_a_tag():
    table = {
        "entries": [
            {
                "text": "Use a dose below 70% < of the usual one.",
                "status": "reviewed",
                "loinc": "LA26422-8",
                "display": "Decrease dose",
            }
        ]
    }
    assert code_for("Use a dose below 70% &lt; of the usual one.", table) == {
        "code": "LA26422-8",
        "display": "Decrease dose",
    }


def test_two_rows_holding_the_same_sentence_are_refused():
    """A rejected row must not be overridden by a reviewed duplicate, or the reverse."""
    duplicated = {
        "entries": [
            {"text": "Avoid use", "status": "rejected", "rationale": "x"},
            {
                "text": "Avoid  use ",
                "status": "reviewed",
                "loinc": "LA26421-0",
                "display": "Consider alternative medication",
            },
        ]
    }
    try:
        code_for("Avoid use", duplicated)
    except ValueError as exc:
        assert "same sentence" in str(exc)
    else:
        raise AssertionError("a duplicated sentence was accepted")


def test_the_shipped_decisions_are_the_ones_that_were_signed_off():
    """Editing a row's status or code, or adding one, must be a deliberate act: the
    digest in the table's review block changes with it, and updating it says the
    owner has looked at the change (see the block's own scope)."""
    table = json.loads(recommendation_codes.TABLE.read_text(encoding="utf-8"))
    assert recommendation_codes.decisions_sha256(table["entries"]) == (
        table["review"]["decisions_sha256"]
    ), "a medication recommendation code row changed since the owner signed off"
    assert len(
        {normalize_recommendation_text(e["text"]) for e in table["entries"]}
    ) == len(table["entries"])


def test_blocks_become_spaces_and_inline_tags_do_not():
    assert (
        plain_text_from_html(
            "Text<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
        )
        == "Text A B 1 2"
    )
    assert (
        plain_text_from_html("one<br/>two<br />three<br>four") == "one two three four"
    )
    assert plain_text_from_html("<ul><li>a</li><li>b</li></ul>c") == "a b c"
    assert plain_text_from_html("x<sup>2</sup> <a href='u'>link</a>") == "x2 link"
    assert plain_text_from_html("a &lt;b&gt; c") == "a <b> c"  # entities come last


def test_the_table_was_read_from_the_pharmcat_the_stack_pins():
    """A new PharmCAT may reword, add or drop recommendations, and a sentence the table
    has no row for is simply uncoded. Raising the pin must prompt the review:
    `python3 scripts/build_medication_recommendation_codes.py <new jar>` lists what
    changed, and the owner reviews the rows before this version and the table's
    `review.decisions_sha256` are updated (docs/developer/contributing.md)."""
    table = json.loads(recommendation_codes.TABLE.read_text(encoding="utf-8"))
    assert table["pharmcat_version"] == compose_pins.pharmcat_version(), (
        f"the medication recommendation code table was read from PharmCAT "
        f"{table['pharmcat_version']} and the stack pins {compose_pins.pharmcat_version()}"
    )


def test_a_contained_sentence_is_not_the_same_key():
    assert normalize_recommendation_text("Avoid use") != normalize_recommendation_text(
        "Avoid use if the patient is a child"
    )


def test_a_reviewed_sentence_returns_its_loinc_answer():
    assert (
        code_for(
            "Select alternative drug not predominantly metabolized by CYP2D6 (i.e., granisetron).",
            REVIEWED,
        )
        == _REVIEWED_ANSWER
    )


def test_a_rejected_or_unknown_sentence_returns_nothing():
    assert code_for("Avoid use", REVIEWED) is None
    assert (
        code_for("Initiate therapy with recommended starting dose.", REVIEWED) is None
    )


def test_a_reviewed_row_with_a_code_outside_the_five_is_refused():
    bad = {"entries": [{**REVIEWED["entries"][0], "loinc": "LA99999-9"}]}
    try:
        code_for("x", bad)
    except ValueError:
        return
    raise AssertionError("bad code accepted")


def test_a_reviewed_row_with_the_wrong_display_is_refused():
    row = {**REVIEWED["entries"][0], "display": "Try another drug"}
    _refuses({"entries": [row]})


def test_a_reviewed_row_with_a_whitespace_display_is_refused():
    row = {**REVIEWED["entries"][0], "display": "   "}
    _refuses({"entries": [row]})


def test_a_reviewed_row_with_no_display_returns_the_official_one():
    row = {
        key: value for key, value in REVIEWED["entries"][0].items() if key != "display"
    }
    assert code_for(row["text"], {"entries": [row]}) == _REVIEWED_ANSWER


def test_a_reviewed_row_with_no_code_is_refused():
    row = {
        key: value for key, value in REVIEWED["entries"][0].items() if key != "loinc"
    }
    _refuses({"entries": [row]})


def test_a_rejected_row_that_carries_a_code_is_refused():
    row = {**REVIEWED["entries"][1], "loinc": "LA26421-0"}
    _refuses({"entries": [row]})


def test_a_status_other_than_reviewed_or_rejected_is_refused():
    row = {**REVIEWED["entries"][0], "status": "pending"}
    _refuses({"entries": [row]})


def test_a_bad_row_is_refused_before_a_matching_sentence_is_used():
    bad = {
        "entries": [
            REVIEWED["entries"][0],
            {**REVIEWED["entries"][0], "text": "other", "loinc": "LA99999-9"},
        ]
    }
    try:
        code_for(REVIEWED["entries"][0]["text"], bad)
    except ValueError:
        return
    raise AssertionError("bad row skipped because another row matched")


def test_a_newline_still_matches_the_reviewed_sentence():
    sentence = REVIEWED["entries"][0]["text"]
    broken = sentence.replace(" (i.e., ", "\n(i.e., ")
    assert code_for(broken, REVIEWED) == _REVIEWED_ANSWER


def test_a_longer_sentence_that_contains_the_reviewed_one_returns_nothing():
    assert code_for(REVIEWED["entries"][0]["text"] + " Extra words.", REVIEWED) is None


def test_the_shipped_table_codes_a_reviewed_alternative_and_not_avoid_use():
    assert code_for(
        "Select alternative drug not predominantly metabolized by CYP2D6 (i.e., granisetron)."
    ) == {"code": "LA26421-0", "display": "Consider alternative medication"}
    assert code_for("Avoid use") is None


def _assert_unreadable_table_logs_once(caplog) -> None:
    recommendation_codes._loaded_table.cache_clear()
    try:
        with caplog.at_level(logging.WARNING):
            assert code_for("Avoid use") is None
            assert code_for("Avoid use") is None
        assert len(caplog.records) == 1
    finally:
        recommendation_codes._loaded_table.cache_clear()


def test_a_missing_shipped_file_logs_once_and_returns_nothing(
    monkeypatch, caplog, tmp_path
):
    monkeypatch.setattr(recommendation_codes, "TABLE", tmp_path / "missing.json")
    _assert_unreadable_table_logs_once(caplog)


def test_an_unreadable_shipped_file_logs_once_and_returns_nothing(
    monkeypatch, caplog, tmp_path
):
    broken = tmp_path / "medication_recommendation_codes.json"
    broken.write_text("{", encoding="utf-8")
    monkeypatch.setattr(recommendation_codes, "TABLE", broken)
    _assert_unreadable_table_logs_once(caplog)


def test_an_invalid_shipped_entry_raises(monkeypatch, tmp_path):
    path = tmp_path / "medication_recommendation_codes.json"
    path.write_text(
        '{"entries": [{"text": "Avoid use", "status": "reviewed"}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(recommendation_codes, "TABLE", path)
    recommendation_codes._loaded_table.cache_clear()
    try:
        try:
            code_for("something else")
        except ValueError:
            return
        raise AssertionError("invalid shipped entry accepted")
    finally:
        recommendation_codes._loaded_table.cache_clear()


def _queue_script():
    path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "build_medication_recommendation_codes.py"
    )
    spec = importlib.util.spec_from_file_location(
        "build_medication_recommendation_codes", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _guidance_jar(path: Path, guidance: dict) -> Path:
    """A jar with prescribing guidance where pharmcat.jar keeps it."""
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr(
            "org/pharmgkb/pharmcat/reporter/prescribing_guidance.json",
            json.dumps(guidance),
        )
    return path


def test_the_queue_groups_identical_text_and_does_not_assign_a_code(tmp_path, capsys):
    shared = "<p>Select alternative drug.</p>\n"
    guidance = {
        "guidelines": [
            {
                "guideline": {
                    "id": "PA166104939",
                    "source": "CPIC",
                    "relatedChemicals": [{"id": "PA448385", "name": "ondansetron"}],
                },
                "recommendations": [
                    {
                        "id": "PA166298292",
                        "population": "general",
                        "text": {"html": shared},
                        "alternateDrugAvailable": True,
                        "dosingInformation": False,
                        "otherPrescribingGuidance": False,
                        "relatedChemicals": [{"id": "PA448385", "name": "ondansetron"}],
                    },
                    {
                        "id": "PA166298293",
                        "population": "pediatric",
                        "text": {"html": shared},
                        "alternateDrugAvailable": True,
                        "dosingInformation": False,
                        "otherPrescribingGuidance": False,
                        "relatedChemicals": [
                            {"id": "PA166104939", "name": "tropisetron"}
                        ],
                    },
                    {
                        "id": "PA166297580",
                        "population": "general",
                        "text": {
                            "html": (
                                "<p>Initiate therapy with recommended "
                                "starting dose.</p>\n"
                            )
                        },
                        "alternateDrugAvailable": False,
                        "dosingInformation": False,
                        "otherPrescribingGuidance": False,
                        "relatedChemicals": [{"id": "PA449053", "name": "codeine"}],
                    },
                    {
                        "id": "PA166297581",
                        "population": "general",
                        "text": {"html": "<p>Avoid use and decrease the dose.</p>\n"},
                        "alternateDrugAvailable": True,
                        "dosingInformation": True,
                        "otherPrescribingGuidance": False,
                        "relatedChemicals": [{"id": "PA451906", "name": "warfarin"}],
                    },
                ],
            }
        ]
    }
    jar = _guidance_jar(tmp_path / "pharmcat.jar", guidance)
    queue = _queue_script()
    with zipfile.ZipFile(jar) as archive:
        loaded = json.loads(
            archive.read("org/pharmgkb/pharmcat/reporter/prescribing_guidance.json")
        )
    rows = queue.queue_rows(loaded, map_entries=[])
    shared_rows = [row for row in rows if row["count"] == 2]
    assert len(shared_rows) == 1
    assert "loinc" not in shared_rows[0]
    assert any(row["alternate_only"] for row in rows)

    assert queue.main([str(jar), "--alternative-only"]) == 0
    kept = json.loads(capsys.readouterr().out)
    assert kept
    assert all(
        row["alternateDrugAvailable"] is True
        and row["dosingInformation"] is False
        and row["otherPrescribingGuidance"] is False
        for row in kept
    )
    assert len(kept) < len(rows)


def test_an_escaped_report_sentence_and_the_jar_html_share_one_key(tmp_path):
    escaped = "&quot;May alter systemic concentrations.&quot;"
    html = f"<p>{escaped}</p>\n"
    shared = plain_text_from_html(html)
    assert shared == '"May alter systemic concentrations."'
    assert normalize_recommendation_text(escaped) != shared

    guidance = {
        "guidelines": [
            {
                "guideline": {
                    "id": "PA166104939",
                    "source": "FDA",
                    "relatedChemicals": [{"id": "PA448385", "name": "desflurane"}],
                },
                "recommendations": [
                    {
                        "id": "PA166298292",
                        "population": "general",
                        "text": {"html": html},
                        "alternateDrugAvailable": False,
                        "dosingInformation": False,
                        "otherPrescribingGuidance": True,
                        "relatedChemicals": [{"id": "PA448385", "name": "desflurane"}],
                    }
                ],
            }
        ]
    }
    jar = _guidance_jar(tmp_path / "pharmcat.jar", guidance)
    queue = _queue_script()
    with zipfile.ZipFile(jar) as archive:
        loaded = json.loads(
            archive.read("org/pharmgkb/pharmcat/reporter/prescribing_guidance.json")
        )
    rows = queue.queue_rows(loaded, map_entries=[])
    known = {row["text"] for row in rows}
    assert known == {shared}

    report_path = tmp_path / "report.json"
    report_path.write_text(
        json.dumps(
            {
                "annotations": [
                    {"drugRecommendation": None},
                    {"drugRecommendation": escaped},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert queue.report_mismatches(str(report_path), known) == []

    # PharmCAT keeps a list's markup in the report; the guard must read it as the jar's.
    listed_html = "<ol>\n<li>Choose an alternative.\nConsider the risks.</li>\n</ol>\n"
    report_path.write_text(
        json.dumps({"annotations": [{"drugRecommendation": listed_html.strip()}]}),
        encoding="utf-8",
    )
    assert (
        queue.report_mismatches(str(report_path), {plain_text_from_html(listed_html)})
        == []
    )

    reviewed = {
        "entries": [
            {
                "text": shared,
                "status": "reviewed",
                "loinc": "LA26421-0",
                "display": "Consider alternative medication",
            }
        ]
    }
    assert code_for(escaped, reviewed) == _REVIEWED_ANSWER
