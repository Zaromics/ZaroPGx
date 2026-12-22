"""Medication Tasks carry ClinPGx's three tags, and a LOINC code only when reviewed.

The tags are the annotation booleans already on the lane recommendation. A code
comes from ``code_for`` and nowhere else: the shipped map has no reviewed row,
so a test that needs one points ``code_for`` at its own table.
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
TAG_SYSTEM = "https://zaropgx.org/fhir/CodeSystem/clinpgx-prescribing-tag"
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


def _coded_bundle(gene_extra=None, genes=None, recommendation_genes=None):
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
