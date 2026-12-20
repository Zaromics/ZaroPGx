#!/usr/bin/env python3
"""Compare the phenotypes PharmCAT's data assigns with CPIC's current ones.

PharmCAT ships a snapshot of CPIC's diplotype-to-phenotype tables inside its jar
(org/pharmgkb/pharmcat/phenotype/<GENE>.json). CPIC corrects its tables between
PharmCAT releases, so the phenotype printed in the report can lag the guideline.
Measured 2026-12-14 for PharmCAT 3.4.0 (data 2026-07-13): every gene matches CPIC
except TPMT, where the May 2026 correction to the thiopurine guideline's Table 1 made
a no-function allele with *8 (decreased function) an Intermediate Metabolizer and
PharmCAT still says Possible Intermediate Metabolizer, on 38 diplotypes. CPIC's
recommendations for the two are the same.

Run it on every PharmCAT bump, and before a release:

    scripts/pharmcat_vs_cpic.py --image zaromicsresearch/zaropgx-pharmcat:<tag>
    scripts/pharmcat_vs_cpic.py --jar path/to/pharmcat.jar

It prints, per gene, the diplotypes the two assign different phenotypes and the
diplotypes only one side has (an allele CPIC has added since, which PharmCAT cannot
call). Exit status: 0 when no phenotype differs, 1 when one does, 2 when CPIC's API
or the jar could not be read.
"""

from __future__ import annotations

import argparse
import collections
import io
import json
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile
from typing import Dict, Iterable, List, Tuple

API = "https://api.cpicpgx.org/v1/diplotype"
PREFIX = "org/pharmgkb/pharmcat/phenotype/"
PAGE = 10000


def key(diplotype: str) -> str:
    """One spelling for a diplotype: no spaces, the two halves in a fixed order."""
    halves = diplotype.replace(" ", "").split("/")
    return "/".join(sorted(halves)) if len(halves) == 2 else diplotype.replace(" ", "")


def pharmcat_tables(jar_bytes: bytes) -> Dict[str, Dict[str, str]]:
    """Gene -> {diplotype: phenotype}, from the phenotype files in a PharmCAT jar."""
    out: Dict[str, Dict[str, str]] = {}
    with zipfile.ZipFile(io.BytesIO(jar_bytes)) as jar:
        for name in jar.namelist():
            if not (name.startswith(PREFIX) and name.endswith(".json")):
                continue
            data = json.loads(jar.read(name))
            if not isinstance(data, dict) or "diplotypes" not in data:
                continue
            gene = str(data.get("gene") or name[len(PREFIX) : -5])
            out[gene] = {
                key(d["diplotype"]): d.get("generesult") or ""
                for d in data["diplotypes"]
            }
    return out


def cpic_table(gene: str) -> Dict[str, str]:
    """{diplotype: phenotype} for one gene, from CPIC's API."""
    rows: List[dict] = []
    offset = 0
    while True:
        query = urllib.parse.urlencode(
            {
                "genesymbol": f"eq.{gene}",
                "select": "diplotype,generesult",
                "order": "diplotype",
                "limit": PAGE,
                "offset": offset,
            }
        )
        # CPIC's server refuses urllib's default User-Agent with 403.
        request = urllib.request.Request(
            f"{API}?{query}", headers={"User-Agent": "zaropgx-pharmcat-vs-cpic"}
        )
        with urllib.request.urlopen(request, timeout=120) as resp:
            page = json.load(resp)
        rows.extend(page)
        if len(page) < PAGE:
            return {key(r["diplotype"]): r.get("generesult") or "" for r in rows}
        offset += PAGE


def compare(
    pharmcat: Dict[str, str], cpic: Dict[str, str]
) -> Tuple[List[Tuple[str, str, str]], List[str], List[str]]:
    """(differing phenotypes, diplotypes only CPIC has, only PharmCAT has)."""
    differ = [
        (d, pharmcat[d], cpic[d])
        for d in sorted(set(pharmcat) & set(cpic))
        if pharmcat[d] != cpic[d]
    ]
    return differ, sorted(set(cpic) - set(pharmcat)), sorted(set(pharmcat) - set(cpic))


def alleles(diplotypes: Iterable[str]) -> List[str]:
    return sorted({a for d in diplotypes for a in d.split("/")})


def read_jar(args) -> bytes:
    if args.jar:
        with open(args.jar, "rb") as fh:
            return fh.read()
    return subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat",
         args.image, "/pharmcat/pharmcat.jar"],
        check=True, capture_output=True,
    ).stdout


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--jar", help="a pharmcat.jar")
    src.add_argument("--image", help="a pharmcat image; the jar is read out of it")
    args = ap.parse_args(argv)
    try:
        tables = pharmcat_tables(read_jar(args))
    except (OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(f"could not read the PharmCAT jar: {exc}", file=sys.stderr)
        return 2
    if not tables:
        print("no phenotype tables in the jar", file=sys.stderr)
        return 2
    differing = 0
    for gene in sorted(tables):
        try:
            cpic = cpic_table(gene.replace("_", "-"))
        except OSError as exc:
            print(f"could not read CPIC's table for {gene}: {exc}", file=sys.stderr)
            return 2
        if not cpic:
            print(f"{gene:8} not in CPIC's diplotype table")
            continue
        differ, only_cpic, only_pharmcat = compare(tables[gene], cpic)
        differing += len(differ)
        print(
            f"{gene:8} {len(tables[gene]):6} diplotypes, {len(differ)} phenotype(s) "
            f"differ, {len(only_cpic)} only in CPIC, {len(only_pharmcat)} only in PharmCAT"
        )
        for (was, now), n in collections.Counter((a, b) for _, a, b in differ).items():
            shown = [d for d, a, b in differ if (a, b) == (was, now)][:5]
            print(f"         {n} PharmCAT {was!r}, CPIC {now!r}: {', '.join(shown)}")
        new = sorted(set(alleles(only_cpic)) - set(alleles(tables[gene])))
        if new:
            print(f"         alleles only CPIC has: {', '.join(new)}")
    print(f"{differing} diplotype(s) with a different phenotype")
    return 1 if differing else 0


if __name__ == "__main__":
    sys.exit(main())
