"""A CYP2D6 call whose printed *36 count exon 9 contradicts.

*36 carries CYP2D7's exon 9, so the share of CYP2D6-type reads there counts *36
copies. NA18565's printed ``*10/*36 + *10`` predicts 0.40; 176 reads measured 0.205,
which rules that count out. The chromosome split is not in these reads, so the
printed diplotype and activity score stay as called, and the report adds a
sample-level note. NA18545's two arrangements hold the same copies, so exon 9
does not contradict either, and its reporting is left alone.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.reports import exon9 as report_exon9

DATA = Path(__file__).resolve().parents[1] / "test_data"
EXAMPLE_JSON = DATA / "pharmcat.example.v340.report.json"


def _row(diplotype="*10/*36 + *10", activity=0.5):
    return {
        "gene": "CYP2D6",
        "diplotype": diplotype,
        "phenotype": "Intermediate Metabolizer",
        "activity_score": activity,
        "call_source": "OUTSIDE",
        "tool_source": "PYPGX",
    }


# NA18565: 36 CYP2D6-type exon 9 fragments of 176, share 0.205, 99.9% interval
# about 0.12-0.32. The printed call predicts 0.40.
NA18565_EXON9 = {
    "status": "done",
    "reads": 176,
    "share": 0.205,
    "low": 0.12,
    "high": 0.32,
    "counts": {"CYP2D6": 36, "CYP2D7": 140, "ambiguous": 0},
}

# NA18545: share 0.298 from 161 reads, interval 0.20-0.43, which fits both
# arrangements' predicted 0.333.
NA18545_EXON9 = {
    "status": "done",
    "reads": 161,
    "share": 0.298,
    "low": 0.20,
    "high": 0.43,
    "counts": {"CYP2D6": 48, "CYP2D7": 113, "ambiguous": 0},
}


def test_the_printed_call_predicts_its_exon9_share():
    assert report_exon9.expected_share("*10/*36 + *10") == pytest.approx(0.4)
    assert report_exon9.expected_share("*10/*36x2") == pytest.approx(0.2)
    assert report_exon9.expected_share("*36 + *10/*36 + *10") == pytest.approx(1 / 3)
    assert report_exon9.expected_share("*5/*36x2+*10x2") == pytest.approx(1 / 3)


def test_na18565s_printed_star36_count_is_contradicted():
    row = _row()
    found = report_exon9.annotate_genes([row], {"exon9": NA18565_EXON9})
    assert "CYP2D6" in found
    note = row["exon9_conflict"]
    assert "printed *36 count" in note["call_note"]
    assert "printed *36 count" in note["note"]
    # The printed call and activity stay as called: the reads do not show the split.
    assert row["diplotype"] == "*10/*36 + *10"
    assert row["activity_score"] == 0.5
    assert row.get("diplotype_display") in (None, "*10/*36 + *10")
    assert "*10/*36x2" not in note["call_note"]
    assert "*10/*36x2" not in note["note"]


def test_na18545s_exon9_share_does_not_change_reporting():
    row = _row(diplotype="*36 + *10/*36 + *10", activity=0.5)
    found = report_exon9.annotate_genes([row], {"exon9": NA18545_EXON9})
    assert found == {}
    assert "exon9_conflict" not in row
    assert row["diplotype"] == "*36 + *10/*36 + *10"
    assert row["activity_score"] == 0.5


def test_a_call_without_star36_is_not_given_this_note():
    row = _row(diplotype="*1/*2", activity=1.5)
    assert report_exon9.annotate_genes([row], {"exon9": NA18565_EXON9}) == {}
    assert "exon9_conflict" not in row


def test_too_few_reads_do_not_contradict_the_count():
    evidence = dict(NA18565_EXON9, reads=10, too_few=True)
    row = _row()
    assert report_exon9.annotate_genes([row], {"exon9": evidence}) == {}


def test_a_run_without_exon9_counts_costs_the_note_not_the_report():
    row = _row()
    assert report_exon9.annotate_genes([row], {}) == {}
    assert report_exon9.annotate_genes([row], {"status": "done"}) == {}


def _with_outside_cyp2d6(data, diplotype, alleles, activity):
    gene = data["genes"]["CYP2D6"]
    gene["callSource"] = "OUTSIDE"
    allele = dict(gene["sourceDiplotypes"][0]["allele1"])
    pair = dict(gene["sourceDiplotypes"][0])
    pair["allele1"] = {**allele, "name": alleles[0]}
    pair["allele2"] = {**allele, "name": alleles[1]}
    pair["phenotypes"] = ["Intermediate Metabolizer"]
    pair["activityScore"] = str(activity)
    pair["label"] = diplotype
    gene["sourceDiplotypes"] = [pair]
    gene["recommendationDiplotypes"] = [pair]
    return data


def _rendered(monkeypatch, tmp_path, diplotype, alleles, activity, exon9, pypgx):
    pytest.importorskip("weasyprint")
    import app.reports.generator as generator_module

    (tmp_path / "read_phase.json").write_text(
        json.dumps({"status": "done", "pairs": [], "exon9": exon9}),
        encoding="utf-8",
    )
    (tmp_path / "pypgx_result.json").write_text(json.dumps(pypgx), encoding="utf-8")
    for key in list(generator_module.REPORT_CONFIG):
        if key.startswith(("write_", "show_")):
            monkeypatch.setitem(
                generator_module.REPORT_CONFIG, key, key == "write_html"
            )
    data = _with_outside_cyp2d6(
        json.loads(EXAMPLE_JSON.read_text(encoding="utf-8")),
        diplotype,
        alleles,
        activity,
    )
    result = generator_module.generate_report(
        {"data": data}, str(tmp_path), {"id": "p1"}, job_id=None
    )
    return (tmp_path / result["html_path"].split("/")[-1]).read_text(encoding="utf-8")


NA18565_PYPGX = {
    "results": {
        "CYP2D6": {
            "success": True,
            "diplotype": "*10/*36 + *10",
            "details": {"activity_score": 0.5, "phenotype": "Intermediate Metabolizer"},
            "methods": {"cnv_model": True},
        }
    }
}

NA18545_PYPGX = {
    "results": {
        "CYP2D6": {
            "success": True,
            "diplotype": "*36 + *10/*36 + *10",
            "details": {"activity_score": 0.5, "phenotype": "Intermediate Metabolizer"},
            "methods": {"cnv_model": True},
        }
    }
}


def test_the_exon9_note_reaches_na18565s_page(monkeypatch, tmp_path):
    page = _rendered(
        monkeypatch,
        tmp_path,
        "*10/*36 + *10",
        ("*10", "*36 + *10"),
        0.5,
        NA18565_EXON9,
        NA18565_PYPGX,
    )
    assert "printed *36 count" in page
    assert "*10/*36 + *10" in page
    assert "0.5" in page
    assert "*10/*36x2" not in page


def test_the_service_counts_exon9_fragments_the_same_way_as_the_getrm_script(
    tmp_path,
):
    """The production counter is docker/pypgx/exon9_share.py; the GeT-RM script
    measured the same sites. A synthetic BAM is enough to show they agree."""
    import importlib.util

    pysam = pytest.importorskip("pysam")
    service_path = (
        Path(__file__).resolve().parents[1] / "docker" / "pypgx" / "exon9_share.py"
    )
    spec = importlib.util.spec_from_file_location("pypgx_exon9_share", service_path)
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)

    start = min(position for position, _, _ in service.SITES) - 1
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chr22", "LN": 5e7}],
    }
    bam = tmp_path / "s.bam"
    reads = [
        ("a", 0, "own"),
        ("b", service.TO_CYP2D7, "other"),
    ]
    with pysam.AlignmentFile(str(bam), "wb", header=header) as out:
        for name, shift, kind in reads:
            bases = ["A"] * 100
            for position, own, other in service.SITES:
                bases[position - 1 - start] = own if kind == "own" else other
            read = pysam.AlignedSegment(out.header)
            read.query_name, read.flag, read.reference_id = name, 0, 0
            read.reference_start, read.mapping_quality = start + shift, 60
            sequence = "".join(bases)
            read.cigartuples = [(0, len(sequence))]
            read.query_sequence = sequence
            read.query_qualities = pysam.qualitystring_to_array("?" * len(sequence))
            out.write(read)
    pysam.index(str(bam))
    assert service.count(bam) == {"CYP2D6": 1, "CYP2D7": 1, "ambiguous": 0}
    counted = service.check(bam, "GRCh38")
    assert counted["status"] == "done"
    assert counted["too_few"] is True


def test_na18545s_page_is_unchanged_by_exon9(monkeypatch, tmp_path):
    page = _rendered(
        monkeypatch,
        tmp_path,
        "*36 + *10/*36 + *10",
        ("*36 + *10", "*36 + *10"),
        0.5,
        NA18545_EXON9,
        NA18545_PYPGX,
    )
    assert "printed *36 count" not in page
    assert "*36 + *10/*36 + *10" in page
