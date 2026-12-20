"""scripts/pharmcat_vs_cpic.py: PharmCAT's phenotype snapshot against CPIC's tables.

Offline: a jar built in memory, CPIC's API replaced. What it must get right is the
comparison -- one spelling for a diplotype on both sides, a phenotype difference
counted and returned as a failure, an allele only CPIC has named.
"""

from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pharmcat_vs_cpic.py"
spec = importlib.util.spec_from_file_location("pharmcat_vs_cpic", SCRIPT)
drift = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drift)


def _jar(tmp_path, tables):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as jar:
        for gene, rows in tables.items():
            jar.writestr(
                f"{drift.PREFIX}{gene}.json",
                json.dumps(
                    {
                        "gene": gene,
                        "diplotypes": [
                            {"diplotype": d, "generesult": p} for d, p in rows.items()
                        ],
                    }
                ),
            )
        jar.writestr(f"{drift.PREFIX}Phenotyper.class", b"")
    path = tmp_path / "pharmcat.jar"
    path.write_bytes(buf.getvalue())
    return path


def test_one_spelling_for_a_diplotype():
    assert drift.key("*1/*13 + *1x2") == drift.key("*13+*1x2/*1")
    assert drift.key("*8/*3A") == drift.key("*3A/*8")


def test_a_phenotype_cpic_has_corrected_fails_the_check(tmp_path, monkeypatch, capsys):
    jar = _jar(
        tmp_path,
        {
            "TPMT": {
                "*1/*1": "Normal Metabolizer",
                "*3A/*8": "Possible Intermediate Metabolizer",
            },
            "NUDT15": {"*1/*1": "Normal Metabolizer"},
        },
    )
    cpic = {
        "TPMT": {"*1/*1": "Normal Metabolizer", "*8/*3A": "Intermediate Metabolizer"},
        "NUDT15": {"*1/*1": "Normal Metabolizer", "*1/*2": "Intermediate Metabolizer"},
    }
    monkeypatch.setattr(
        drift, "cpic_table", lambda g: {drift.key(d): p for d, p in cpic[g].items()}
    )

    assert drift.main(["--jar", str(jar)]) == 1
    out = capsys.readouterr().out
    assert "TPMT" in out and "1 phenotype(s) differ" in out
    assert "'Possible Intermediate Metabolizer', CPIC 'Intermediate Metabolizer'" in out
    assert "alleles only CPIC has: *2" in out
    assert out.rstrip().endswith("1 diplotype(s) with a different phenotype")


def test_matching_tables_pass(tmp_path, monkeypatch):
    jar = _jar(tmp_path, {"CYP2C19": {"*1/*2": "Intermediate Metabolizer"}})
    monkeypatch.setattr(
        drift, "cpic_table", lambda g: {"*1/*2": "Intermediate Metabolizer"}
    )
    assert drift.main(["--jar", str(jar)]) == 0


def test_an_unreachable_cpic_is_not_a_pass(tmp_path, monkeypatch):
    jar = _jar(tmp_path, {"CYP2C19": {"*1/*2": "Intermediate Metabolizer"}})

    def down(gene):
        raise OSError("connection refused")

    monkeypatch.setattr(drift, "cpic_table", down)
    assert drift.main(["--jar", str(jar)]) == 2
