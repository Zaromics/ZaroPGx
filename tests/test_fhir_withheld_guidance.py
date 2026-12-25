"""Advice resting only on a withheld gene says so in the FHIR bundle too.

The report marks the drug card; the bundle sent the same advice with nothing beside
it, to whatever reads it.
"""

from __future__ import annotations

import json
from typing import Any, Dict
from unittest.mock import MagicMock

from app.reports.cyp2d6_copy_number_gate import note_override
from app.services.fhir_export_service import FHIRExportService

GR = "http://hl7.org/fhir/uv/genomics-reporting/StructureDefinition/"

_COPY_NUMBER = {"CYP2D6": {"cyp2d6_withheld": {"gene": "CYP2D6"}}}
_NO_GENOTYPE = (
    "No genotype under this guidance. CYP2D6 had its verdict withheld: its copy "
    "number could not be measured, so no genotype-based action follows from it."
)


def _bundle(genes=("CYP2D6",), gene_extra=None) -> Dict[str, Any]:
    gene_rows = []
    for symbol in genes:
        row = {"gene": symbol, "diplotype": "*1/*1", "phenotype": "Normal Metabolizer"}
        row.update((gene_extra or {}).get(symbol, {}))
        gene_rows.append(row)
    result = FHIRExportService(MagicMock()).export_pgx_report(
        run_id="run-1",
        patient_info={"id": "patient-1"},
        pharmcat_data={
            "pharmcat_version": "3.5.1",
            "total_genes": len(gene_rows),
            "genes": gene_rows,
            "drugRecommendations": [
                {
                    "drug": "codeine",
                    "genes": list(genes),
                    "recommendations": [
                        {"recommendation": "Avoid use", "classification": "Strong"}
                    ],
                }
            ],
        },
        output_format="json",
    )
    assert result["success"], result
    return json.loads(result["content"])


def _task(bundle: Dict[str, Any]) -> Dict[str, Any]:
    (task,) = [
        entry["resource"]
        for entry in bundle["entry"]
        if entry["resource"].get("meta", {}).get("profile")
        == [GR + "medication-recommendation"]
    ]
    return task


def _implication(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """The drug's implication, which the Task's reasonReference names."""
    reason = _task(bundle)["reasonReference"]["reference"]
    (found,) = [
        entry["resource"] for entry in bundle["entry"] if entry["fullUrl"] == reason
    ]
    return found


def test_advice_on_a_withheld_gene_says_no_genotype_is_under_it():
    bundle = _bundle(gene_extra=_COPY_NUMBER)
    assert _task(bundle)["note"] == [{"text": _NO_GENOTYPE}]
    assert _implication(bundle)["note"] == [{"text": _NO_GENOTYPE}]


def test_advice_on_a_called_gene_carries_no_such_note():
    bundle = _bundle(genes=("CYP2C19",), gene_extra=_COPY_NUMBER)
    assert "note" not in _task(bundle)
    assert "note" not in _implication(bundle)


def test_advice_two_gates_withheld_gives_each_genes_reason():
    bundle = _bundle(
        genes=("CYP2C19", "CYP2D6"),
        gene_extra={
            "CYP2C19": {"tier1_withheld": {"gene": "CYP2C19", "missing": ["*2"]}},
            **_COPY_NUMBER,
        },
    )
    (note,) = _task(bundle)["note"]
    assert "CYP2C19, CYP2D6 had their verdict withheld" in note["text"]
    assert "CYP2C19: the data could not assess the alleles" in note["text"]
    assert "CYP2D6: its copy number could not be measured" in note["text"]


def test_advice_on_a_withheld_and_a_called_gene_says_part_has_none():
    bundle = _bundle(genes=("CYP2C19", "CYP2D6"), gene_extra=_COPY_NUMBER)
    (note,) = _task(bundle)["note"]
    assert note["text"].startswith("Part of this guidance has no genotype under it.")
    assert _implication(bundle)["note"] == [note]


def test_a_cyp2d6_call_shown_by_configuration_says_so_in_the_bundle():
    row = {
        "gene": "CYP2D6",
        "diplotype": "*1/*4",
        "tool_source": "PyPGx",
        "call_source": "OUTSIDE",
    }
    assert note_override([row], ["CYP2D6"])
    bundle = _bundle(gene_extra={"CYP2D6": row})
    assert "without copy number" in json.dumps(bundle)
