"""Medication Tasks carry ClinPGx's three tags, and a LOINC code only when reviewed.

The tags are the annotation booleans already on the lane recommendation. A code
comes from ``code_for`` and nowhere else; most tests here point it at their own table
(the shipped one holds 21 reviewed rows, tests/test_recommendation_codes.py).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict
from unittest.mock import MagicMock

import app.services.fhir.recommendation_codes as recommendation_codes
import app.services.fhir_export_service as fhir_export_service
from app.services.fhir_export_service import FHIRExportService
from tests.test_recommendation_codes import REVIEWED

GR = "http://hl7.org/fhir/uv/genomics-reporting/StructureDefinition/"
TAG_SYSTEM = "urn:zaropgx:clinpgx-prescribing-tag"
REVIEWED_SENTENCE = REVIEWED["entries"][0]["text"]

_TAGS = {
    "alternate_drug": False,
    "dosing_information": True,
    "other_prescribing_guidance": False,
}

_TAG_INPUTS = [
    {
        "type": {
            "coding": [
                {
                    "system": TAG_SYSTEM,
                    "code": "alternate-drug",
                    "display": "ClinPGx tag: alternate drug",
                }
            ]
        },
        "valueBoolean": False,
    },
    {
        "type": {
            "coding": [
                {
                    "system": TAG_SYSTEM,
                    "code": "dosing-information",
                    "display": "ClinPGx tag: dosing information",
                }
            ]
        },
        "valueBoolean": True,
    },
    {
        "type": {
            "coding": [
                {
                    "system": TAG_SYSTEM,
                    "code": "other-prescribing-guidance",
                    "display": "ClinPGx tag: other prescribing guidance",
                }
            ]
        },
        "valueBoolean": False,
    },
]


def _bundle(recommendation: Dict[str, Any], output_format: str = "json"):
    data = {
        "pharmcat_version": "3.4.0",
        "total_genes": 1,
        "genes": [
            {
                "gene": "CYP2D6",
                "diplotype": "*1/*4",
                "phenotype": "Intermediate Metabolizer",
                "activity_score": "1.0",
                "allele1": "*1",
                "allele2": "*4",
            }
        ],
        "drugRecommendations": [
            {
                "drug": "codeine",
                "genes": ["CYP2D6"],
                "recommendations": [recommendation],
            }
        ],
    }
    result = FHIRExportService(MagicMock()).export_pgx_report(
        run_id="run-1",
        patient_info={"id": "patient-1"},
        pharmcat_data=data,
        output_format=output_format,
    )
    assert result["success"], result
    if output_format == "xml":
        return result["content"]
    return json.loads(result["content"])


def _task(bundle: Dict[str, Any]) -> Dict[str, Any]:
    tasks = [
        entry["resource"]
        for entry in bundle["entry"]
        if entry["resource"].get("meta", {}).get("profile")
        == [GR + "medication-recommendation"]
    ]
    (task,) = tasks
    return task


def _point_code_for(monkeypatch, table: Dict[str, Any]) -> None:
    """Production calls ``code_for(rec_text)``. This supplies the test table."""
    original = recommendation_codes.code_for

    def pointed(text, table_arg=None):
        return original(text, table)

    monkeypatch.setattr(recommendation_codes, "code_for", pointed)
    monkeypatch.setattr(fhir_export_service, "code_for", pointed, raising=False)


def test_three_bool_tags_are_inputs_and_an_unreviewed_sentence_has_no_code():
    bundle = _bundle(
        {
            "recommendation": "Avoid use",
            "classification": "Moderate",
            **_TAGS,
        }
    )
    task = _task(bundle)
    assert "code" not in task
    assert task["input"][0]["type"]["coding"][0]["code"] == "51963-7"
    assert task["input"][1] == {
        "type": {"text": "Strength of recommendation"},
        "valueCodeableConcept": {"text": "Moderate"},
    }
    assert task["input"][2:] == _TAG_INPUTS


_REVIEWED_ONDANSETRON = "Select alternative drug not predominantly metabolized by CYP2D6 (i.e., granisetron)."


def _coded_bundle(
    gene_extra=None,
    genes=None,
    recommendation_genes=None,
    conditions=None,
    change_genes=None,
):
    gene_rows = []
    for symbol in genes or ["CYP2D6"]:
        row = {"gene": symbol, "diplotype": "*1/*1", "phenotype": "Normal Metabolizer"}
        if gene_extra and symbol in gene_extra:
            row.update(gene_extra[symbol])
        gene_rows.append(row)
    recommendation = {
        "recommendation": _REVIEWED_ONDANSETRON,
        "classification": "Strong",
        "alternate_drug": True,
        "dosing_information": False,
        "other_prescribing_guidance": False,
    }
    if recommendation_genes is not None:
        recommendation["recommendation_genes"] = recommendation_genes
    if conditions is not None:
        recommendation["conditions"] = conditions
    if change_genes is not None:
        recommendation["change_genes"] = change_genes
        recommendation["prescribing_changes"] = ["alternative drug"]
    data = {
        "pharmcat_version": "3.5.1",
        "genes": gene_rows,
        "drugRecommendations": [
            {
                "drug": "ondansetron",
                "genes": genes or ["CYP2D6"],
                "recommendations": [recommendation],
            }
        ],
    }
    result = FHIRExportService(MagicMock()).export_pgx_report(
        run_id="run-1",
        patient_info={"id": "patient-1"},
        pharmcat_data=data,
        output_format="json",
    )
    assert result["success"], result
    return json.loads(result["content"])


def test_a_withheld_call_does_not_receive_the_reviewed_code():
    bundle = _coded_bundle(
        gene_extra={"CYP2D6": {"tier1_withheld": {"gene": "CYP2D6", "missing": ["*5"]}}}
    )
    task = _task(bundle)
    assert "code" not in task
    assert task["description"] == _REVIEWED_ONDANSETRON
    assert any(
        item.get("valueBoolean") is True
        for item in task["input"]
        if item.get("type", {}).get("coding", [{}])[0].get("code") == "alternate-drug"
    )


def test_a_call_the_copy_number_gate_withheld_does_not_receive_the_code_either():
    """The other gate that empties a verdict (app/reports/cyp2d6_copy_number_gate.py).

    Its mark is cyp2d6_withheld, and the set of withheld genes was built from
    tier1_withheld alone, so a recommendation resting on CYP2D6 kept "Consider
    alternative medication" over a verdict the report had withheld. Three of the
    reviewed sentences are CYP2D6's own ("not predominantly metabolized by CYP2D6").
    """
    bundle = _coded_bundle(
        gene_extra={
            "CYP2D6": {
                "cyp2d6_withheld": {
                    "gene": "CYP2D6",
                    "snv_diplotype": "*1/*1",
                    "misses": "a *5 deletion",
                }
            }
        }
    )
    task = _task(bundle)
    assert "code" not in task
    assert task["description"] == _REVIEWED_ONDANSETRON


def test_a_recommendation_keeps_its_code_while_one_of_its_genes_still_has_a_call():
    bundle = _coded_bundle(
        genes=["CYP2D6", "CYP2C19"],
        recommendation_genes=["CYP2D6", "CYP2C19"],
        gene_extra={
            "CYP2D6": {"tier1_withheld": {"gene": "CYP2D6", "missing": ["*5"]}}
        },
    )
    task = _task(bundle)
    assert task["code"]["coding"][0]["code"] == "LA26421-0"


def test_a_reviewed_sentence_sets_the_loinc_task_code(monkeypatch):
    _point_code_for(monkeypatch, REVIEWED)
    bundle = _bundle(
        {
            "recommendation": REVIEWED_SENTENCE,
            "classification": "Moderate",
            **_TAGS,
        }
    )
    task = _task(bundle)
    assert task["code"]["coding"][0] == {
        "system": "http://loinc.org",
        "code": "LA26421-0",
        "display": "Consider alternative medication",
    }
    assert task["input"][2:] == _TAG_INPUTS


def test_a_recommendation_without_tag_keys_has_no_tag_inputs_or_code():
    bundle = _bundle({"recommendation": "Avoid use", "classification": "Moderate"})
    task = _task(bundle)
    assert "code" not in task
    assert len(task["input"]) == 2
    assert task["input"][0]["type"]["coding"][0]["code"] == "51963-7"
    assert task["input"][1] == {
        "type": {"text": "Strength of recommendation"},
        "valueCodeableConcept": {"text": "Moderate"},
    }
    assert all("valueBoolean" not in item for item in task["input"])
    assert TAG_SYSTEM not in json.dumps(task)


def test_a_missing_tag_key_exports_no_tag_inputs():
    present = {key: value for key, value in _TAGS.items() if key != "alternate_drug"}
    bundle = _bundle({"recommendation": "Avoid use", **present})
    task = _task(bundle)
    assert all("valueBoolean" not in item for item in task["input"])
    assert TAG_SYSTEM not in json.dumps(task)
    assert "code" not in task


def test_a_non_bool_tag_exports_no_tag_inputs():
    bundle = _bundle(
        {
            "recommendation": "Avoid use",
            "alternate_drug": False,
            "dosing_information": "false",
            "other_prescribing_guidance": True,
        }
    )
    task = _task(bundle)
    assert all("valueBoolean" not in item for item in task["input"])
    assert TAG_SYSTEM not in json.dumps(task)


def test_a_false_tag_is_a_value_boolean_in_xml():
    xml = _bundle(
        {"recommendation": "Avoid use", **_TAGS},
        output_format="xml",
    )
    assert 'valueBoolean value="false"' in xml
    assert 'valueBoolean value="true"' in xml


def test_a_loader_error_omits_the_code_and_logs(monkeypatch, caplog):
    _point_code_for(monkeypatch, {"entries": "nope"})
    with caplog.at_level(logging.WARNING):
        bundle = _bundle({"recommendation": "Avoid use", **_TAGS})
    task = _task(bundle)
    assert "code" not in task
    assert task["input"][1:] == _TAG_INPUTS
    assert "No medication recommendation code" in caplog.text


def test_advice_on_a_withheld_and_an_uncalled_gene_is_not_coded_either():
    """Nothing genotype-based is under it, as its own note says."""
    bundle = _coded_bundle(
        genes=["CYP2C19", "CYP2D6"],
        gene_extra={
            "CYP2C19": {"diplotype": "Unknown/Unknown"},
            "CYP2D6": {"cyp2d6_withheld": {"gene": "CYP2D6"}},
        },
    )
    assert "code" not in _task(bundle)
    assert _task(bundle)["note"][0]["text"].startswith("No genotype under")


def test_a_sentence_picked_with_a_withheld_call_is_not_coded():
    """The page counts it for the called gene, labeled (the owner's call: label only);
    the Task, which the owner kept as it was, stays uncoded: "not metabolized by
    CYP2D6" is not the called gene's advice. change_genes makes the card change
    something, so it is the standing that leaves the code off, not the absence of a
    change."""
    bundle = _coded_bundle(
        genes=["CYP2C19", "CYP2D6"],
        gene_extra={"CYP2D6": {"cyp2d6_withheld": {"gene": "CYP2D6"}}},
        conditions=[
            ("CYP2C19", "Normal Metabolizer", ["*1/*1"]),
            ("CYP2D6", "Ultrarapid Metabolizer", ["*1x2/*1"]),
        ],
        change_genes=["CYP2C19", "CYP2D6"],
    )
    assert "code" not in _task(bundle)
    assert _task(bundle)["note"][0]["text"].startswith(
        "This guidance was chosen with a withheld call."
    )


def test_a_sentence_kept_for_the_called_gene_keeps_its_code():
    """The report counts it for the called gene (the withheld gene's result it was
    looked up with was a normal one), so its Task carries the code like the page."""
    bundle = _coded_bundle(
        genes=["CYP2C19", "CYP2D6"],
        gene_extra={"CYP2D6": {"cyp2d6_withheld": {"gene": "CYP2D6"}}},
        conditions=[
            ("CYP2C19", "Poor Metabolizer", ["*2/*2"]),
            ("CYP2D6", "Normal Metabolizer", ["*1/*1"]),
        ],
        change_genes=["CYP2C19"],
    )
    assert _task(bundle)["code"]
    assert (
        "looked up with a normal result for CYP2D6" in _task(bundle)["note"][0]["text"]
    )


def test_a_sentence_whose_only_change_is_the_withheld_genes_is_not_coded():
    """The page leaves such a card out of its charts even where the result it was
    looked up with was a normal one; the Task's code follows the page."""
    bundle = _coded_bundle(
        genes=["CYP2C19", "CYP2D6"],
        gene_extra={"CYP2D6": {"cyp2d6_withheld": {"gene": "CYP2D6"}}},
        conditions=[
            ("CYP2C19", "Normal Metabolizer", ["*1/*1"]),
            ("CYP2D6", "Normal Metabolizer", ["*1/*1"]),
        ],
        change_genes=["CYP2D6"],
    )
    assert "code" not in _task(bundle)
