"""CYP2D6's verdict is withheld when the run could not measure copy number.

The reasoning is in app/reports/cyp2d6_copy_number_gate.py.
"""

import asyncio
import re
from pathlib import Path

import pytest

from app.reports.cyp2d6_copy_number_gate import (
    overridden_alert,
    override_requested,
    withheld_alert,
    withhold_cyp2d6_without_copy_number,
    would_withhold,
)


def _row(gene="CYP2D6", diplotype="*1/*1", **extra):
    """One gene row as the report builds it: CYP2D6 as PharmCAT carries it, which is
    the call PyPGx supplied as an outside call (call_source/tool_source are the fields
    app/reports/provenance.py reads, and P is what they resolve to)."""
    row = {
        "gene": gene,
        "diplotype": diplotype,
        "diplotype_display": diplotype,
        "phenotype": "Normal Metabolizer",
        "activity_score": "2.0",
        "call_source": "OUTSIDE",
        "tool_source": "PyPGx",
    }
    row.update(extra)
    return row


# --------------------------------------------------------------------------
# What is withheld
# --------------------------------------------------------------------------


def test_a_cyp2d6_call_without_copy_number_loses_its_verdict_and_says_why():
    rows = [_row()]
    assert withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"]) is True
    assert rows[0]["diplotype"] == ""
    assert rows[0]["phenotype"] == ""
    assert rows[0]["activity_score"] == ""
    note = rows[0]["no_call_note"]
    assert "copy number" in note.lower()
    assert "*5" in note and "duplication" in note.lower()


def test_the_withheld_row_keeps_what_the_small_variants_did_say():
    """The genotype from small variants is true and stays readable; only the phenotype
    and the guidance resting on it go."""
    rows = [_row(diplotype="*1/*4")]
    withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"])
    assert rows[0]["cyp2d6_withheld"]["snv_diplotype"] == "*1/*4"


def test_the_genotype_keeps_the_count_of_positions_read_as_reference():
    """NA12878's public exome: *1/*1 from a sample that is *3/*68+*4, with most
    positions unread. Both places that repeat the genotype have to say so."""
    unread = (
        "69 of 121 positions had no reads in the alignment and were read as reference"
    )
    rows = [_row(positions_note=unread)]
    withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"])
    assert f"the genotype was *1/*1 ({unread})." in rows[0]["no_call_note"]
    assert f"the genotype was *1/*1 ({unread})." in withheld_alert(rows)


def test_a_call_with_copy_number_is_left_exactly_as_it_is():
    """A whole-genome alignment: PyPGx's models ran, so CYP2D6 is not in the list."""
    rows = [_row(diplotype="*3/*68+*4")]
    before = dict(rows[0])
    assert withhold_cyp2d6_without_copy_number(rows, []) is False
    assert rows[0] == before


@pytest.mark.parametrize("gene", ["GSTM1", "UGT2B17", "CYP2A6", "CYP2B6", "SULT1A1"])
def test_no_other_gene_is_withheld_for_copy_number(gene):
    """AMP publishes a minimum set naming duplication interrogation for CYP2D6. The
    other SV genes keep their calls and their existing note."""
    rows = [_row(gene=gene, diplotype="*1/*1")]
    before = dict(rows[0])
    assert withhold_cyp2d6_without_copy_number(rows, [gene]) is False
    assert rows[0] == before


def test_a_cyp2d6_call_this_pipeline_did_not_make_is_left_alone():
    """OUTSIDECALLSOVERRIDE: PharmCAT took a laboratory's CYP2D6 rather than PyPGx's.
    Its maker may have measured copy number, and nothing here knows they did not, so
    it is not this gate's call to withhold -- the same rule copy_number.py follows when
    it declines to put a note on such a row."""
    rows = [_row(diplotype="*1/*3", tool_source=None)]
    before = dict(rows[0])
    assert withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"]) is False
    assert rows[0] == before


def test_the_override_does_not_mark_a_call_this_pipeline_did_not_make():
    rows = [_row(tool_source=None)]
    withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"], override=True)
    assert "cyp2d6_gate_overridden" not in rows[0]


def test_a_call_pharmcats_own_matcher_made_is_left_alone():
    """Not reachable for CYP2D6 today -- PharmCAT does not call it from a VCF -- but the
    gate asks about provenance rather than trusting the gene name to imply it."""
    rows = [_row(call_source="MATCHER", tool_source=None)]
    before = dict(rows[0])
    assert withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"]) is False
    assert rows[0] == before


@pytest.mark.parametrize("diplotype", ["", "Unknown/Unknown", "N/A", "-"])
def test_a_row_that_holds_no_call_is_not_withheld_again(diplotype):
    """PharmCAT's own Unknown/Unknown keeps its own reason; overwriting it would
    replace a specific reason with this general one."""
    rows = [_row(diplotype=diplotype)]
    before = dict(rows[0])
    assert withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"]) is False
    assert rows[0] == before


def test_a_row_that_is_not_a_dict_is_skipped():
    rows = ["CYP2D6", None, 7, _row()]
    assert withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"]) is True


@pytest.mark.parametrize("genes", [None, [], ["GSTM1"], "CYP2D6"])
def test_nothing_happens_without_cyp2d6_in_the_list(genes):
    rows = [_row()]
    before = dict(rows[0])
    assert withhold_cyp2d6_without_copy_number(rows, genes) is False
    assert rows[0] == before


# --------------------------------------------------------------------------
# The override
# --------------------------------------------------------------------------


def test_the_override_keeps_the_call():
    rows = [_row(diplotype="*1/*4")]
    assert withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"], override=True) is False
    assert rows[0]["diplotype"] == "*1/*4"
    assert rows[0]["phenotype"] == "Normal Metabolizer"


def test_the_override_leaves_the_row_untouched():
    """Not even a marker: the row already carries copy_number.py's note, and what the
    override owes the reader is the alert, not a second note saying the same thing."""
    rows = [_row()]
    before = dict(rows[0])
    withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"], override=True)
    assert rows[0] == before


def test_the_report_still_owes_the_reader_a_statement():
    """A silent fail-open is the hazard this gate exists to prevent, so the caller can
    still find out that a call was let through."""
    assert would_withhold([_row()], ["CYP2D6"]) is True


@pytest.mark.parametrize(
    "rows,genes",
    [
        ([_row()], []),
        ([_row(diplotype="Unknown/Unknown")], ["CYP2D6"]),
        ([_row(tool_source=None)], ["CYP2D6"]),
        ([_row(gene="GSTM1")], ["GSTM1"]),
        ([], ["CYP2D6"]),
    ],
)
def test_nothing_is_owed_when_the_gate_would_not_have_fired(rows, genes):
    """An overridden run whose copy number was measured anyway, or whose CYP2D6 is
    nobody's here to withhold, has nothing to disclose."""
    assert would_withhold(rows, genes) is False


def test_the_alert_says_what_was_withheld_and_what_would_resolve_it():
    rows = [_row()]
    withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"])
    alert = withheld_alert(rows)
    assert "CYP2D6" in alert
    assert "copy number" in alert.lower()
    # What the reader can do about it.
    assert "alignment" in alert.lower()
    # The two error directions, named rather than scored.
    assert "*5" in alert or "deletion" in alert.lower()


def test_there_is_no_alert_when_nothing_was_withheld():
    assert withheld_alert([_row()]) is None
    assert withheld_alert([]) is None
    assert withheld_alert(None) is None


def test_the_overridden_alert_says_the_gate_was_bypassed_and_the_error_rate():
    alert = overridden_alert()
    assert "CYP2D6" in alert
    assert "copy number" in alert.lower()
    # The measured rate, so the reader can weigh the call rather than trust it.
    assert "1 in 9" in alert
    assert "REPORT_CYP2D6_WITHOUT_COPY_NUMBER" in alert


def test_the_two_statements_are_never_both_due():
    """One run cannot both withhold CYP2D6 and report it without copy number."""
    for override in (False, True):
        rows = [_row()]
        withheld = withhold_cyp2d6_without_copy_number(
            rows, ["CYP2D6"], override=override
        )
        assert withheld is not override
        assert (withheld_alert(rows) is not None) is withheld


def test_the_alert_escapes_what_it_is_given():
    rows = [_row(diplotype="<script>*1/*1</script>")]
    withhold_cyp2d6_without_copy_number(rows, ["CYP2D6"])
    assert "<script>" not in withheld_alert(rows)


# --------------------------------------------------------------------------
# Where the override comes from
# --------------------------------------------------------------------------


def test_the_job_metadata_decides(monkeypatch):
    """Upload resolved the form choice against the instance default and stored the
    answer, so the job's own record is what the report follows."""
    monkeypatch.delenv("REPORT_CYP2D6_WITHOUT_COPY_NUMBER", raising=False)
    assert override_requested({"report_cyp2d6_without_copy_number": True}) is True
    assert override_requested({"report_cyp2d6_without_copy_number": False}) is False


def test_the_job_metadata_wins_over_the_environment(monkeypatch):
    """A job uploaded with the box unticked keeps its answer on an instance whose
    default is on, and the other way round."""
    monkeypatch.setenv("REPORT_CYP2D6_WITHOUT_COPY_NUMBER", "true")
    assert override_requested({"report_cyp2d6_without_copy_number": False}) is False
    monkeypatch.setenv("REPORT_CYP2D6_WITHOUT_COPY_NUMBER", "false")
    assert override_requested({"report_cyp2d6_without_copy_number": True}) is True


@pytest.mark.parametrize("meta", [None, {}, {"other": 1}, "not-a-mapping", 7])
def test_without_a_record_the_environment_decides(monkeypatch, meta):
    """A report rebuilt without its job (/reprocess-report) has no metadata."""
    monkeypatch.setenv("REPORT_CYP2D6_WITHOUT_COPY_NUMBER", "true")
    assert override_requested(meta) is True
    monkeypatch.delenv("REPORT_CYP2D6_WITHOUT_COPY_NUMBER", raising=False)
    assert override_requested(meta) is False


def test_the_gate_is_on_by_default(monkeypatch):
    """Nothing set anywhere: CYP2D6 without copy number is withheld."""
    monkeypatch.delenv("REPORT_CYP2D6_WITHOUT_COPY_NUMBER", raising=False)
    assert override_requested({}) is False
    rows = [_row()]
    assert (
        withhold_cyp2d6_without_copy_number(
            rows, ["CYP2D6"], override=override_requested({})
        )
        is True
    )


def test_the_guidance_says_why_this_gene_has_no_genotype():
    """The Tier 1 gate's own clause names alleles the data could not assess, which is
    not what happened here, so the drug card gets this gate's reason instead."""
    from app.reports.cyp2d6_copy_number_gate import NO_CALL_REASON
    from app.reports.tier1_gate import mark_recommendations_without_a_call

    recs = [{"drug": "codeine", "recommendation_genes": ["CYP2D6"]}]
    assert mark_recommendations_without_a_call(recs, ["CYP2D6"], NO_CALL_REASON) == 1
    assert recs[0]["tier1_no_call"] == ["CYP2D6"]
    assert recs[0]["tier1_no_call_reason"] == "its copy number could not be measured"


def test_the_tier_1_gate_keeps_its_own_clause():
    """Called without a reason, as the SNV gate calls it, nothing is overridden."""
    from app.reports.tier1_gate import mark_recommendations_without_a_call

    recs = [{"drug": "warfarin", "recommendation_genes": ["CYP2C9"]}]
    mark_recommendations_without_a_call(recs, ["CYP2C9"])
    assert "tier1_no_call_reason" not in recs[0]


APP = Path(__file__).resolve().parents[1] / "app"


def test_every_upload_option_checkbox_is_sent():
    """The option checkboxes have no name, so only the upload script can send them."""
    page = (APP / "templates" / "index.html").read_text(encoding="utf-8")
    script = (APP / "static" / "js" / "GenomeDownloadProgress.js").read_text(
        encoding="utf-8"
    )
    flags = re.findall(r'<input type="checkbox"[^>]*data-flag="([a-z0-9_]+)"', page)
    assert "report_cyp2d6_without_copy_number" in flags
    for flag in flags:
        assert f"formData.append('{flag}'" in script, f"{flag} is never sent"


def test_the_pypgx_switch_setting_survives_in_services_config(monkeypatch):
    """A second "pypgx" entry in the dict replaced PYPGX_ENABLED with True."""
    from app import main

    monkeypatch.setattr(main, "PYPGX_ENABLED", False)
    pypgx = asyncio.run(main.services_config())["services"]["pypgx"]
    assert pypgx["enabled"] is False
    assert pypgx["report_cyp2d6_without_copy_number"] is False


def test_the_interactive_note_ends_with_one_period():
    """PyPGx's own reasons are fragments; the gate's note is already a sentence."""
    from app.reports.generator import env

    macros = env.get_template("_pypgx_evidence.html").module
    row = {"gene": "CYP2D6", "diplotype": "", "tool_source": "PyPGx"}
    row["no_call_note"] = "From small variants alone the genotype was *3/*4."
    assert ".." not in str(macros.call_notes(row))
    row["no_call_note"] = "no reads over the gene"
    assert "no reads over the gene." in str(macros.call_notes(row))
