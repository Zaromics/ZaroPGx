"""A withheld verdict is withheld on every surface, not only in the gene table.

Each test is a surface an adversarial review found still naming the withheld call, or
advice resting on it shown with nothing beside it.
"""

from __future__ import annotations

import html
import json
import re

import pytest

from app.reports import evidence, generator, withheld
from app.reports.cyp2d6_copy_number_gate import withhold_cyp2d6_without_copy_number
from app.reports.tier1_gate import (
    mark_recommendations_without_a_call,
    withhold_inadequate_calls,
)

_ALLELE_KEYS = {
    "allele1": "*1",
    "allele2": "*4",
    "function1": "Normal function",
    "function2": "No function",
    "all_diplotypes": [{"diplotype": "*1/*4"}],
    "diplotype_candidates": [{"diplotype": "*1/*4", "phenotype": "Intermediate"}],
}


def _cyp2d6(**extra):
    row = {
        "gene": "CYP2D6",
        "diplotype": "*1/*4",
        "diplotype_display": "*1/*4",
        "phenotype": "Intermediate Metabolizer",
        "activity_score": "1.0",
        "call_source": "OUTSIDE",
        "tool_source": "PyPGx",
    }
    row.update(extra)
    return row


def _tier1_report(*uncalled):
    gene = {"geneSymbol": "CYP2C19", "uncalledHaplotypes": list(uncalled)}
    return {"genes": {"CYP2C19": gene}}


def test_the_copy_number_gate_clears_the_alleles_too():
    row = _cyp2d6(**_ALLELE_KEYS)
    assert withhold_cyp2d6_without_copy_number([row], ["CYP2D6"])
    assert [row[key] for key in _ALLELE_KEYS] == [""] * len(_ALLELE_KEYS)


def test_the_tier1_gate_clears_the_alleles_too():
    row = dict(_ALLELE_KEYS, gene="CYP2C19", diplotype="*1/*4")
    assert withhold_inadequate_calls([row], _tier1_report("*2", "*3", "*17"))
    assert [row[key] for key in _ALLELE_KEYS] == [""] * len(_ALLELE_KEYS)


def test_the_summary_takes_no_call_from_the_tsv_that_the_gene_row_lacks():
    """/reprocess-report reruns PharmCAT without the outside call, so the CYP2D6 row is
    Unknown and never marked; the first run's TSV still calls it."""
    tsv = [
        {
            "gene": "CYP2D6",
            "diplotype_display": "*1/*4",
            "rec_lookup_phenotype": "Intermediate Metabolizer",
            "outside_call": "yes",
        }
    ]
    none = {"gene": "CYP2D6", "diplotype": "Unknown", "call_source": "NONE"}
    rows = generator.summary_rows(tsv, [none])
    (row,) = [r for r in rows if r["gene"] == "CYP2D6"]
    assert not row["called"] and row["diplotype"] == ""
    # With a call on the row, a placeholder, or no row at all, the TSV is shown.
    for diplotypes in (
        [{"gene": "CYP2D6", "diplotype": "*1/*4"}],
        [{"gene": "CYP2D6", "diplotype": "", "not_tested": True}],  # placeholder
        [],
    ):
        rows = generator.summary_rows(tsv, diplotypes)
        (row,) = [r for r in rows if r["gene"] == "CYP2D6"]
        assert row["called"] and row["diplotype"] == "*1/*4"


def _message(rule, kind, text, gene):
    return {
        "rule_name": rule,
        "exception_type": kind,
        "message": text,
        "matches": {"gene": gene},
    }


_MESSAGES = [
    _message(
        "CYP2C19 *17 check for *4B",
        "ambiguity",
        "Warning! Haplotype matches *17 (increased function allele); however, the "
        "existence of *4 (no function allele) cannot be ruled out.",
        "CYP2C19",
    ),
    _message(
        "prefer-sample-data",
        "note",
        "PharmCAT would have called *1/*1 but it has been ignored.",
        "CYP2C19",
    ),
    _message(
        "missing-variants",
        "note",
        "Some position data used to define CYP2C19 alleles is missing.",
        "CYP2C19",
    ),
]


def _messages_report():
    return {
        "genes": {"CYP2C19": {"geneSymbol": "CYP2C19", "messages": _MESSAGES}},
        "drugs": {
            "CPIC": {"clopidogrel": {"name": "clopidogrel", "messages": _MESSAGES[:1]}}
        },
    }


@pytest.mark.parametrize("is_withheld", [True, False])
def test_pharmcats_notes_name_no_allele_of_a_withheld_gene(is_withheld):
    row = {"gene": "CYP2C19", "diplotype": "*1/*17"}
    if is_withheld:
        row = {"gene": "CYP2C19", "diplotype": "", "tier1_withheld": {"gene": "x"}}
    rec = {"drug": "clopidogrel"}
    generator.attach_pharmcat_messages(_messages_report(), [row], [rec])
    shown = " ".join(
        p for e in row.get("pharmcat_messages", []) for p in e["paragraphs"]
    )
    drug = " ".join(
        p for e in rec.get("pharmcat_messages", []) for p in e["paragraphs"]
    )
    # A note that names no allele of the sample's is kept either way.
    assert "Some position data" in shown
    assert ("*17" in shown) is not is_withheld
    assert ("would have called" in shown) is not is_withheld
    assert ("*17" in drug) is not is_withheld


def _rec(genes, text="Avoid use", **extra):
    rec = {
        "drug": "amitriptyline",
        "gene": genes[0],
        "recommendation_genes": list(genes),
        "recommendation": text,
        "classification": "Strong",
        "guideline_source": "CPIC",
    }
    rec.update(extra)
    return rec


def _mark(recs, rows):
    why = withheld.reasons(rows)
    return mark_recommendations_without_a_call(
        recs, sorted(why), why=why, called=withheld.called_genes(rows)
    )


def _withheld_row(gene):
    return {"gene": gene, "diplotype": "", "cyp2d6_withheld": {"gene": gene}}


def _called_row(gene):
    return {"gene": gene, "diplotype": "*1/*1"}


def test_advice_on_a_withheld_and_an_uncalled_gene_has_no_genotype_under_it():
    recs = [_rec(["CYP2C19", "CYP2D6"])]
    rows = [_withheld_row("CYP2D6"), {"gene": "CYP2C19", "diplotype": "Unknown"}]
    assert _mark(recs, rows) == 1
    assert recs[0]["tier1_no_call"] == ["CYP2D6"]
    assert recs[0]["tier1_no_call_reason"].endswith("CYP2C19 was not called")


def test_advice_on_a_withheld_and_a_called_gene_says_part_has_none():
    recs = [_rec(["CYP2C19", "CYP2D6"])]
    assert _mark(recs, [_withheld_row("CYP2D6"), _called_row("CYP2C19")]) == 0
    assert "tier1_no_call" not in recs[0]
    assert recs[0]["partly_withheld"] == ["CYP2D6"]
    assert "copy number" in recs[0]["partly_withheld_reason"]


@pytest.mark.parametrize("order", [1, -1])
def test_a_card_is_marked_from_every_gene_it_is_headed_with(order):
    """One card for one text, headed with both recommendations' genes; its note came
    from whichever was listed first."""
    recs = [_rec(["CYP2D6"]), _rec(["CYP2C19"])][::order]
    _mark(recs, [_withheld_row("CYP2D6"), _called_row("CYP2C19")])
    for rec in recs:
        assert "tier1_no_call" not in rec
        assert rec["partly_withheld"] == ["CYP2D6"]


def test_applies_if_names_no_withheld_call():
    conditions = [("CYP2D6", "Poor Metabolizer", ["*4/*4"])]
    other = [("CYP2D6", "Normal Metabolizer", ["*1/*1"])]
    both = [("CYP2C19", "Poor Metabolizer", ["*2/*2"])]
    rest = [("CYP2C19", "Normal Metabolizer", ["*1/*1"])]
    recs = [
        _rec(["CYP2D6", "CYP2C19"], "A", conditions=conditions + both),
        _rec(["CYP2D6", "CYP2C19"], "B", conditions=other + rest),
    ]
    generator.label_conditional_recommendations(recs)
    assert "*4/*4" in recs[0]["applies_if"]
    generator.drop_withheld_conditions(recs, {"CYP2D6"})
    suffix = " and a particular CYP2D6 result, which is not called"
    assert [r["applies_if"] for r in recs] == [
        "CYP2C19 Poor Metabolizer (*2/*2)" + suffix,
        "CYP2C19 Normal Metabolizer (*1/*1)" + suffix,
    ]


def test_the_network_draws_nothing_from_a_withheld_call():
    recs = [
        _rec(
            ["CYP2C19", "CYP2D6"],
            prescribing_changes=["dose change"],
            change_genes=["CYP2D6", "CYP2C19"],
        ),
        _rec(
            ["CYP2C19", "CYP2D6"],
            "B",
            prescribing_changes=["dose change"],
            change_genes=["CYP2D6"],
        ),
    ]
    _mark(recs, [_withheld_row("CYP2D6"), _called_row("CYP2C19")])
    assert recs[0]["change_genes"] == ["CYP2C19"]
    assert recs[1]["prescribing_changes"] == []


def test_a_withheld_gene_is_not_counted_as_actionable():
    from app.reports.actionable import actionable_findings

    drugs = [
        {
            "drug": "codeine",
            "genes": ["CYP2D6"],
            "recommendations": [
                {
                    "recommendation_genes": ["CYP2D6"],
                    "prescribing_changes": ["alternative drug"],
                }
            ],
        }
    ]
    assert actionable_findings([_called_row("CYP2D6")], drugs)
    assert actionable_findings([_withheld_row("CYP2D6")], drugs) == []


def test_no_rare_variant_alert_names_a_withheld_gene(monkeypatch):
    from app.reports import rarity

    known = {"22-42128241-CT-C": {"text": "rare", "af": 1e-5, "covered": True}}
    monkeypatch.setattr(rarity, "resolve", lambda variants, bundle=None: known)
    record = {
        "supporting_variants": [
            {"allele": "*21", "variants": [{"variant": "22-42128241-CT-C"}]}
        ]
    }
    row = {"gene": "CYP2D6", "diplotype": "*1/*21", "pypgx": record}
    assert rarity.annotate_genes([row])["rare"]
    row = dict(row, diplotype="", cyp2d6_withheld={"gene": "CYP2D6"}, pypgx=record)
    assert rarity.annotate_genes([row])["rare"] == []


def test_no_read_phase_statement_is_made_about_a_withheld_call():
    from app.reports import read_phase

    pair = {"gene": "CYP2D6", "a": "22-1-A-T", "b": "22-2-C-G", "shows": "cis"}
    pair.update(cis=6, trans=0)
    evidence = {"status": "done", "pairs": [pair]}
    called = {"gene": "CYP2D6", "diplotype": "*1/*4", "tool_source": "PyPGx"}
    held = dict(called, diplotype="", cyp2d6_withheld={"gene": "CYP2D6"})
    pypgx = {
        "results": {
            "CYP2D6": {
                "success": True,
                "diplotype": "*1/*4",
                "details": {
                    "supporting_variants": [
                        {"allele": "*1", "variants": [{"variant": "22-1-A-T"}]},
                        {"allele": "*4", "variants": [{"variant": "22-2-C-G"}]},
                    ],
                    "haplotype1": ["*1"],
                    "haplotype2": ["*4"],
                },
            }
        }
    }
    assert read_phase.contradicted(evidence, pypgx), "the fixture contradicts"
    assert read_phase.annotate_genes([dict(called)], evidence, pypgx)
    assert read_phase.annotate_genes([dict(held)], evidence, pypgx) == {}


def test_a_reprocessed_report_does_not_restate_the_outside_call(monkeypatch, tmp_path):
    """Through generate_report: the rows the summary builds from the TSV kept no
    record of which were outside calls."""
    monkeypatch.setattr(generator, "EXECSUM_USE_TSV", True)
    for key in list(generator.REPORT_CONFIG):
        if key.startswith(("write_", "show_")):
            monkeypatch.setitem(generator.REPORT_CONFIG, key, key == "write_html")
    header = (
        "Gene\tSource Diplotype\tPhenotype\tActivity Score\tOutside Call\t"
        "Recommendation Lookup Diplotype\tRecommendation Lookup Phenotype"
    )
    call = "*1/*4\tIntermediate Metabolizer\t1.0\tyes\t*1/*4\tIntermediate Metabolizer"
    (tmp_path / "p1_pgx_pharmcat.tsv").write_text(
        f"PharmCAT 3.5.1\n{header}\nCYP2D6\t{call}\n", encoding="utf-8"
    )
    data = {
        "genes": [
            {"gene": "CYP2D6", "diplotype": "Unknown/Unknown", "call_source": "NONE"}
        ],
        "drugRecommendations": [],
    }
    result = generator.generate_report(
        {"data": data}, str(tmp_path), {"id": "p1"}, job_id=None
    )
    page = (tmp_path / result["html_path"].split("/")[-1]).read_text(encoding="utf-8")
    assert '<tr id="summary-CYP2D6" class="exec-summary-uncalled">' in page


def test_advice_chosen_by_a_withheld_result_still_says_it_depends_on_it():
    """Two texts that differ only by SLCO1B1's candidates, beside a called CYP2C9:
    without a condition they read as two pieces of advice for one patient."""
    low = ("SLCO1B1", "Poor Function", ["*5/*5"])
    normal = ("SLCO1B1", "Normal Function", ["*1/*1"])
    cyp = ("CYP2C9", "Normal Metabolizer", ["*1/*1"])
    recs = [
        _rec(["SLCO1B1", "CYP2C9"], "A", conditions=[low, cyp]),
        _rec(["SLCO1B1", "CYP2C9"], "B", conditions=[normal, cyp]),
    ]
    generator.label_conditional_recommendations(recs)
    generator.drop_withheld_conditions(recs, {"SLCO1B1"})
    for rec in recs:
        assert rec["applies_if"] == "a particular SLCO1B1 result, which is not called"
    # A withheld gene with one candidate chose nothing between these texts.
    recs = [_rec(["CYP2D6", "CYP2C19"], conditions=[("CYP2D6", "PM", ["*4/*4"])])]
    generator.drop_withheld_conditions(recs, {"CYP2D6"})
    assert "applies_if" not in recs[0]


_D6_PM = ("CYP2D6", "Poor Metabolizer", ["*4/*4"])
_D6_NM = ("CYP2D6", "Normal Metabolizer", ["*1/*1"])
_C19 = ("CYP2C19", "Intermediate Metabolizer", ["*1/*2"])
_D6_AND_C19 = [_withheld_row("CYP2D6"), _called_row("CYP2C19")]


def _combined(text="Avoid amitriptyline", conditions=(_D6_PM, _C19), **extra):
    return _rec(
        ["CYP2D6", "CYP2C19"],
        text,
        conditions=list(conditions),
        prescribing_changes=["alternative drug"],
        change_genes=["CYP2D6", "CYP2C19"],
        **extra,
    )


def test_advice_picked_with_a_withheld_call_stays_in_the_charts_for_the_called_gene():
    """The owner's call (2026-12-25), "label only": CPIC's "avoid" for CYP2D6 poor /
    CYP2C19 intermediate is labeled, and counted as 0.4.8 counted it, for the gene
    that still has a call. Never for the withheld CYP2D6."""
    recs = [_combined()]
    assert _mark(recs, _D6_AND_C19) == 0
    assert recs[0]["chosen_with_withheld"] == ["CYP2D6"]
    assert recs[0]["prescribing_changes"] == ["alternative drug"]
    assert recs[0]["change_genes"] == ["CYP2C19"]
    assert not recs[0].get("left_out")
    assert "partly_withheld" not in recs[0] and "tier1_no_call" not in recs[0]


def test_a_chosen_card_with_no_called_gene_to_credit_is_left_out():
    """Everything it changes is the withheld gene's: nobody to count it for."""
    recs = [
        _rec(
            ["CYP2D6", "CYP2C19"],
            "Avoid amitriptyline",
            conditions=[_D6_PM, _C19],
            prescribing_changes=["alternative drug"],
            change_genes=["CYP2D6"],
        )
    ]
    _mark(recs, _D6_AND_C19)
    assert recs[0]["chosen_with_withheld"] == ["CYP2D6"]
    assert recs[0]["prescribing_changes"] == [] and recs[0]["left_out"]


def test_a_card_resting_on_no_called_gene_is_left_out():
    recs = [_rec(["CYP2D6"], prescribing_changes=["alternative drug"])]
    assert _mark(recs, [_withheld_row("CYP2D6")]) == 1
    assert recs[0]["tier1_no_call"] == ["CYP2D6"] and recs[0]["left_out"]


def test_a_card_whose_other_gene_is_not_called_is_left_out_though_it_is_not_withheld():
    """CYP2C19 is uncalled, not withheld, so a change credited to it is nobody's."""
    recs = [
        _rec(
            ["CYP2D6", "CYP2C19"],
            prescribing_changes=["dose change"],
            change_genes=["CYP2C19"],
        )
    ]
    rows = [_withheld_row("CYP2D6"), {"gene": "CYP2C19", "diplotype": "Unknown"}]
    assert _mark(recs, rows) == 1
    assert recs[0]["left_out"] and recs[0]["prescribing_changes"] == []


def test_a_chosen_card_reaches_the_page_counted_for_the_called_gene():
    """Through interactive_report.html: the card the network draws, and no note that
    anything was left out."""
    recs = [_combined(evidence_class="evidence-strong")]
    _mark(recs, _D6_AND_C19)
    page = generator.env.get_template("interactive_report.html").render(
        diplotypes=[],
        recommendations=recs,
        organized_recommendations={},
        patient_id="p",
        report_id="r",
    )
    (genes,) = re.findall(r"data-change-genes='([^']*)'", page)
    (changes,) = re.findall(r"data-prescribing-changes='([^']*)'", page)
    assert json.loads(html.unescape(genes)) == ["CYP2C19"]
    assert json.loads(html.unescape(changes)) == ["alternative drug"]
    assert "data-left-out" not in page


def test_a_text_that_covers_every_result_of_the_withheld_gene_was_not_picked_by_it():
    recs = [_combined("Same", (_D6_PM, _C19)), _combined("Same", (_D6_NM, _C19))]
    _mark(recs, _D6_AND_C19)
    for rec in recs:
        assert rec["partly_withheld"] == ["CYP2D6"]
        assert "chosen_with_withheld" not in rec
    generator.drop_withheld_conditions(recs, {"CYP2D6"})
    assert not any("particular" in rec.get("applies_if", "") for rec in recs)


@pytest.mark.parametrize(
    "template", ["report_template.html", "interactive_report.html"]
)
def test_the_card_says_its_text_was_picked_with_a_withheld_call(template):
    recs = [_combined(evidence_class="evidence-strong")]
    _mark(recs, _D6_AND_C19)
    page = generator.env.get_template(template).render(
        diplotypes=[],
        recommendations=recs,
        organized_recommendations={},
        patient_id="p",
        report_id="r",
    )
    body = " ".join(page.split())
    assert "This guidance was chosen with a withheld call." in body
    assert "CYP2D6 had its verdict withheld" in body
    assert "cannot be applied as written; the result for CYP2C19 still stands." in body


_TPMT_PM = ("TPMT", "Poor Metabolizer", ["*3A/*3A"])
_NUDT15_NM = ("NUDT15", "Normal Metabolizer", ["*1/*1"])
_TPMT_ONLY = [_withheld_row("NUDT15"), _called_row("TPMT")]


def _thiopurine(**extra):
    return _rec(
        ["TPMT", "NUDT15"],
        "Use an alternative",
        conditions=[_TPMT_PM, _NUDT15_NM],
        prescribing_changes=["alternative drug"],
        change_genes=["TPMT", "NUDT15"],
        **extra,
    )


def test_a_called_genes_action_is_kept_beside_a_withheld_normal_result():
    """One annotation per drug looks "picked" by both genes. NUDT15 withheld must not
    take a TPMT poor metabolizer's alternative drug out of the findings."""
    from app.reports import stored_data

    recs = [_thiopurine()]
    _mark(recs, _TPMT_ONLY)
    assert recs[0]["chosen_with_withheld"] == ["NUDT15"]
    assert recs[0]["prescribing_changes"] == ["alternative drug"]
    assert recs[0]["change_genes"] == ["TPMT"] and not recs[0].get("left_out")
    assert recs[0]["chosen_with_withheld_tail"] == (
        "so the advice below was looked up with a normal result for NUDT15, which "
        "this report cannot confirm; the result for TPMT still stands"
    )
    note = withheld.note_for(
        withheld.card_standing(
            [("azathioprine", _thiopurine())],
            withheld.reasons(_TPMT_ONLY),
            withheld.called_genes(_TPMT_ONLY),
        )[0]
    )
    assert "looked up with a normal result for NUDT15" in note
    drug = {"drug": "azathioprine", "genes": [], "recommendations": [_thiopurine()]}
    data = {"drugRecommendations": [drug], "actionable_findings": []}
    stored_data.scrub(data, _TPMT_ONLY)
    assert [f["gene_symbol"] for f in data["actionable_findings"]] == ["TPMT"]


def test_a_standing_read_before_the_conditions_came_out_is_kept():
    """scrub drops the withheld gene's conditions, which are what made the card
    "chosen"; a second pass over the same data must not read it as "part" and, with
    that, give its Task a code."""
    from app.reports import stored_data

    rec = _combined()
    data = {
        "drugRecommendations": [
            {"drug": "amitriptyline", "genes": [], "recommendations": [rec]}
        ]
    }
    stored_data.scrub(data, _D6_AND_C19)
    assert rec["withheld_standing"]["state"] == "chosen"
    assert rec["conditions"] == [_C19]
    stored_data.scrub(data, _D6_AND_C19)
    assert rec["withheld_standing"]["state"] == "chosen"
    assert not rec["withheld_standing"]["counts"]


def test_a_chosen_card_is_an_actionable_finding_for_the_called_gene_only():
    from app.reports import stored_data

    drug = {"drug": "amitriptyline", "genes": [], "recommendations": [_combined()]}
    data = {"drugRecommendations": [drug], "actionable_findings": []}
    stored_data.scrub(data, _D6_AND_C19)
    assert [f["gene_symbol"] for f in data["actionable_findings"]] == ["CYP2C19"]


@pytest.mark.parametrize(
    "stands, picked",
    [
        ({"state": "none", "counts": False, "charts": False}, True),
        ({"state": "chosen", "counts": False, "charts": True}, False),
        # stamped before "charts" existed: counts is what there is
        ({"state": "chosen", "counts": False}, True),
        ({"state": "chosen", "counts": True}, False),
    ],
)
def test_a_card_is_picked_by_its_charts_standing_else_by_its_counts(stands, picked):
    from app.reports.actionable import _picked_by

    assert _picked_by({"withheld_standing": stands}, {"CYP2D6"}) is picked


def test_a_chosen_card_that_changes_nothing_is_not_counted_as_no_change():
    recs = [_combined("Standard dose", (_D6_NM, _C19))]
    recs[0]["prescribing_changes"] = []
    _mark(recs, _D6_AND_C19)
    assert recs[0]["chosen_with_withheld"] == ["CYP2D6"] and recs[0]["left_out"]
    assert "normal result for CYP2D6" in recs[0]["chosen_with_withheld_tail"]


@pytest.mark.parametrize(
    "text",
    [None, "", evidence.NO_RECOMMENDATION_TEXT],
    ids=["json-lane", "empty", "database-lane"],
)
def test_a_card_with_no_text_of_its_own_was_picked_by_no_result(text):
    """CPIC's warfarin entry is a pointer to its dosing algorithm: the same whatever
    CYP2C9's result is, and PharmCAT writes it as the one annotation. The database
    lane writes its placeholder where the JSON lane has nothing."""
    poor = ("CYP2C9", "Poor Metabolizer", ["*3/*3"])
    vkorc1 = ("VKORC1", "Decreased Function", ["rs9923231 T/T"])
    recs = [
        _rec(
            ["CYP2C9", "VKORC1"],
            text,
            drug="warfarin",
            conditions=[poor, vkorc1],
            prescribing_changes=["dose change"],
            change_genes=["CYP2C9", "VKORC1"],
        )
    ]
    _mark(recs, [_withheld_row("CYP2C9"), _called_row("VKORC1")])
    assert recs[0]["partly_withheld"] == ["CYP2C9"]
    assert "chosen_with_withheld" not in recs[0]
    assert recs[0]["prescribing_changes"] == ["dose change"]
    assert recs[0]["change_genes"] == ["VKORC1"] and not recs[0].get("left_out")


def test_a_counted_note_names_the_genes_it_was_looked_up_with_and_reads_plainly():
    assert withheld.chosen_tail(["NUDT15"], ["TPMT"], True) == (
        "so it was looked up with a normal result for NUDT15, which this report "
        "cannot confirm; the result for TPMT still stands"
    )
    assert withheld.chosen_tail(["CYP2D6", "NUDT15"], ["TPMT", "CYP2C19"], True) == (
        "so it was looked up with normal results for CYP2D6 and NUDT15, which this "
        "report cannot confirm; the results for TPMT and CYP2C19 still stand"
    )
    # Never ", ." even where nothing says why.
    lead, rest = withheld.sentence(["CYP2D6"], "why", "chosen")
    assert not rest.endswith(", .") and "cannot be applied as written" in rest
    # A withheld gene the card holds no condition for was not looked up with.
    card = _rec(
        ["CYP2D6", "CYP2C19", "TPMT"],
        conditions=[_D6_NM, _TPMT_PM],
        prescribing_changes=["alternative drug"],
        change_genes=["TPMT"],
    )
    rows = [_withheld_row("CYP2D6"), _withheld_row("CYP2C19"), _called_row("TPMT")]
    (stands,) = withheld.card_standing(
        [("azathioprine", card)], withheld.reasons(rows), withheld.called_genes(rows)
    )
    assert stands["state"] == "chosen" and stands["looked_up"] == ["CYP2D6"]
    assert "normal result for CYP2D6," in withheld.note_for(stands)


def test_the_page_and_the_note_name_the_same_genes_the_card_was_looked_up_with():
    card = _rec(
        ["CYP2D6", "CYP2C19", "TPMT"],
        drug="azathioprine",
        conditions=[_D6_NM, _TPMT_PM],
        prescribing_changes=["alternative drug"],
        change_genes=["TPMT"],
    )
    rows = [_withheld_row("CYP2D6"), _withheld_row("CYP2C19"), _called_row("TPMT")]
    _mark([card], rows)
    # No CYP2C19 result was looked up, so neither says a normal one was.
    assert "a normal result for CYP2D6, which" in card["chosen_with_withheld_tail"]
    (stands,) = withheld.card_standing(
        [("azathioprine", card)], withheld.reasons(rows), withheld.called_genes(rows)
    )
    assert "a normal result for CYP2D6, which" in withheld.note_for(stands)


def test_a_card_whose_only_change_gene_is_withheld_is_counted_by_neither():
    """A card whose only change gene is withheld is left out even where the result it
    was looked up with was normal; the bundle's Task must not keep a code the page
    does not."""
    rec = _rec(
        ["CYP2D6", "CYP2C19"],
        "Switch",
        conditions=[_D6_NM, _C19],
        change_genes=["CYP2D6"],
        prescribing_changes=["dose change"],
    )
    rows = _D6_AND_C19
    why, called = withheld.reasons(rows), withheld.called_genes(rows)
    (stands,) = withheld.card_standing([("amitriptyline", rec)], why, called)
    assert stands["counts"] and stands["state"] == "chosen"
    assert not withheld.counted(rec, stands, set(why))
    assert not withheld.charted(rec, stands, set(why))
    _mark([rec], rows)
    assert rec["left_out"]


@pytest.mark.parametrize("conditions", [(_D6_PM, _C19), (_D6_NM, _C19)])
@pytest.mark.parametrize(
    "change_genes", [["CYP2D6"], ["CYP2C19"], ["CYP2D6", "CYP2C19"]]
)
@pytest.mark.parametrize("changes", [[], ["alternative drug"]])
def test_the_bundle_never_codes_what_the_charts_leave_out(
    conditions, change_genes, changes
):
    """The charts keep a chosen card for the called genes (`charted`) while its Task is
    left uncoded unless the withheld result was a normal one (`counted`). The reverse
    must never hold: a code on a card the charts do not count."""
    rec = _rec(
        ["CYP2D6", "CYP2C19"],
        "x",
        conditions=list(conditions),
        change_genes=change_genes,
        prescribing_changes=changes,
    )
    why, called = withheld.reasons(_D6_AND_C19), withheld.called_genes(_D6_AND_C19)
    (stands,) = withheld.card_standing([("amitriptyline", rec)], why, called)
    if withheld.counted(rec, stands, set(why)):
        assert withheld.charted(rec, stands, set(why))


def test_a_chosen_card_is_charted_but_its_task_is_not_coded():
    """CYP2D6's result it was looked up with is not a normal one: the page counts the
    card for CYP2C19, and the bundle leaves the code off (the owner kept that as is)."""
    rec = _combined()
    why, called = withheld.reasons(_D6_AND_C19), withheld.called_genes(_D6_AND_C19)
    (stands,) = withheld.card_standing([("amitriptyline", rec)], why, called)
    assert stands["state"] == "chosen" and not stands["counts"] and stands["charts"]
    assert withheld.charted(rec, stands, set(why))
    assert not withheld.counted(rec, stands, set(why))


def test_the_interactive_report_says_how_many_it_left_out():
    """With everything left out, the network said no guideline recommends a change."""
    recs = [
        _rec(
            ["CYP2D6"],
            prescribing_changes=["alternative drug"],
            evidence_class="evidence-strong",
        )
    ]
    _mark(recs, [_withheld_row("CYP2D6")])
    page = generator.env.get_template("interactive_report.html").render(
        diplotypes=[],
        recommendations=recs,
        organized_recommendations={},
        patient_id="p",
        report_id="r",
    )
    assert 'data-left-out="1"' in page
    assert (
        "1 recommendation that a withheld call may have decided is not counted" in page
    )
    assert "Each guideline recommendation counted here," in page


def test_the_saved_data_says_what_the_pages_say():
    """The FHIR source and the job keep the report's data: the ungated count, the
    withheld conditions, PharmCAT's implications and its call-naming notes."""
    from app.reports import stored_data

    rec = {
        "recommendation_genes": ["CYP2D6", "CYP2C19"],
        "recommendation": "Avoid amitriptyline",
        "conditions": [_D6_PM, _C19],
        "implications": "CYP2D6: Greatly reduced metabolism",
        "prescribing_changes": ["alternative drug"],
        "change_genes": ["CYP2D6", "CYP2C19"],
    }
    star = _message("x", "ambiguity", "Haplotype matches *17.", "CYP2D6")
    coverage = _message("y", "ambiguity", "CYP2D6 *3 missing: test it.", "CYP2D6")
    data = {
        "drugRecommendations": [
            {"drug": "amitriptyline", "genes": [], "recommendations": [rec]}
        ],
        "messages": [
            dict(star, gene_symbol="CYP2D6"),
            dict(coverage, gene_symbol="CYP2D6"),
        ],
        "warning_messages": [dict(star, gene_symbol="CYP2D6")],
        "actionable_findings": [{"gene_symbol": "CYP2D6"}],
    }
    stored_data.scrub(data, _D6_AND_C19)
    assert rec["conditions"] == [_C19] and "implications" not in rec
    assert rec["withheld_standing"]["state"] == "chosen"
    assert [m["rule_name"] for m in data["messages"]] == ["y"]
    assert data["warning_messages"] == []
    # The card stays for the gene that still has a call, never the withheld one.
    assert [f["gene_symbol"] for f in data["actionable_findings"]] == ["CYP2C19"]


@pytest.mark.parametrize(
    "text, names",
    [
        ("The assigned genotype is *1/*2; however, *2/*35 cannot be ruled out.", True),
        ("Warning! Haplotype matches *17; *4 cannot be ruled out.", True),
        ("CYP3A5 *3 missing: further testing may be warranted.", False),
    ],
)
def test_only_a_note_that_states_the_call_is_dropped(text, names):
    from app.pharmcat.pharmcat_messages import names_a_call

    assert names_a_call({"exception_type": "ambiguity", "message": text}) is names
    assert names_a_call({"kind": "ambiguity", "paragraphs": [text]}) is names


@pytest.mark.parametrize(
    "rule",
    [
        "reference-allele",
        "pcat-dpyd-hapB3-exonic-only",
        "pcat-dpyd-hapB3-intronic-mismatch-exonic",
        "pcat-combo-naming",
        "CYP2C19 *1 missing",
        "UGT1A1*80 without *28 or *37 warning",
    ],
)
def test_a_note_that_states_or_fires_on_the_call_is_dropped_by_its_rule(rule):
    """None of these says "assigned genotype": "The CYP2C19 *38 allele assignment
    is ...", "This genotype was assigned based on ...", a warning fired only by *38."""
    from app.pharmcat.pharmcat_messages import names_a_call

    assert names_a_call({"rule_name": rule, "message": "Some text."})
    assert names_a_call({"rule": rule, "kind": "note", "paragraphs": ["Some text."]})


def test_a_partial_calls_note_is_dropped_by_its_type():
    from app.pharmcat.pharmcat_messages import names_a_call

    assert names_a_call({"rule_name": "x", "exception_type": "combo-partial"})
    assert names_a_call({"rule": "x", "kind": "combo-partial", "paragraphs": []})
