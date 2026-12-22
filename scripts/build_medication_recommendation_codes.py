#!/usr/bin/env python3
"""Print the review queue for medication recommendation codes.

Reads ``org/pharmgkb/pharmcat/reporter/prescribing_guidance.json`` out of a
PharmCAT jar, the same entry ``scripts/build_rxnorm_drugs.py`` reads, and
groups recommendations by the sentence ``plain_text_from_html`` produces.
That sentence is the map key. The script never assigns a LOINC code and
never writes ``config/medication_recommendation_codes.json``.

    python3 scripts/build_medication_recommendation_codes.py pharmcat.jar
    python3 scripts/build_medication_recommendation_codes.py pharmcat.jar \\
        --alternative-only \\
        --report test_data/pharmcat.example.v351.report.json \\
        --out dev-notes/medication-recommendation-queue.json

A map entry whose sentence is no longer in the jar is marked ``retired``.
One whose sentence is still there but whose recommendation ids differ is
marked ``ids-changed``. A sentence already reviewed or rejected, with the
same ids, stays off the queue. ``--out`` may write only under ``dev-notes/``.
With no ``--out``, the queue goes to stdout. ``--report`` requires every
``drugRecommendation`` in that report to equal some converted guidance
sentence after HTML entities are unescaped and whitespace is normalized,
and exits 1 when one does not. A null ``drugRecommendation`` is not a
sentence to match.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.services.fhir.recommendation_codes as recommendation_codes  # noqa: E402
from app.services.fhir.recommendation_codes import (  # noqa: E402
    normalize_recommendation_text,
    plain_text_from_html,
)

GUIDANCE = "org/pharmgkb/pharmcat/reporter/prescribing_guidance.json"
TAG_KEYS = (
    "alternateDrugAvailable",
    "dosingInformation",
    "otherPrescribingGuidance",
)


def _add(items: list[str], value: object) -> None:
    if isinstance(value, str) and value and value not in items:
        items.append(value)


def _chemical_names(chemicals: object) -> list[str]:
    if not chemicals:
        return []
    if not isinstance(chemicals, list):
        raise ValueError("relatedChemicals must be a list")
    names: list[str] = []
    for chemical in chemicals:
        if isinstance(chemical, dict):
            _add(names, chemical.get("name"))
    return names


def _plain_text(rec: dict) -> str:
    body = rec.get("text")
    if not isinstance(body, dict) or not isinstance(body.get("html"), str):
        raise ValueError(
            f"recommendation {rec.get('id')!r} has no HTML text to convert"
        )
    return plain_text_from_html(body["html"])


def _iter_recommendations(guidance: dict):
    """(source, guideline drug names, recommendation) in jar order."""
    if not isinstance(guidance, dict) or not isinstance(
        guidance.get("guidelines"), list
    ):
        raise ValueError("prescribing guidance has no guidelines list")
    for entry in guidance["guidelines"]:
        if not isinstance(entry, dict):
            raise ValueError("prescribing guidance guideline must be an object")
        guideline = entry.get("guideline")
        if not isinstance(guideline, dict):
            raise ValueError("prescribing guidance guideline has no guideline object")
        recommendations = entry.get("recommendations") or []
        if not isinstance(recommendations, list):
            raise ValueError("prescribing guidance recommendations must be a list")
        fallback = _chemical_names(guideline.get("relatedChemicals"))
        source = guideline.get("source")
        for rec in recommendations:
            if not isinstance(rec, dict):
                raise ValueError(
                    "prescribing guidance recommendation must be an object"
                )
            if not isinstance(rec.get("id"), str) or not rec["id"]:
                raise ValueError("prescribing guidance recommendation has no id")
            yield source, fallback, rec


def _group_recommendations(guidance: dict) -> list[tuple[str, dict]]:
    """Distinct sentences in first-seen order."""
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for source, fallback, rec in _iter_recommendations(guidance):
        text = _plain_text(rec)
        if text not in grouped:
            grouped[text] = {
                "recs": [],
                "sources": [],
                "drugs": [],
                "populations": [],
                "ids": [],
            }
            order.append(text)
        group = grouped[text]
        group["recs"].append(rec)
        _add(group["sources"], source)
        names = _chemical_names(rec.get("relatedChemicals")) or fallback
        for name in names:
            _add(group["drugs"], name)
        _add(group["populations"], rec.get("population"))
        _add(group["ids"], rec["id"])
    return [(text, grouped[text]) for text in order]


def _agreed_tags(recs: list[dict]) -> dict[str, bool] | None:
    """The three tags when every member has the same bool for each."""
    agreed: dict[str, bool] = {}
    for key in TAG_KEYS:
        values: list[bool] = []
        for rec in recs:
            value = rec.get(key)
            if not isinstance(value, bool):
                return None
            values.append(value)
        if len(set(values)) != 1:
            return None
        agreed[key] = values[0]
    return agreed


def _alternate_only(tags: dict[str, bool] | None) -> bool:
    if not tags:
        return False
    return (
        tags["alternateDrugAvailable"] is True
        and tags["dosingInformation"] is False
        and tags["otherPrescribingGuidance"] is False
    )


def _map_ids(entry: dict) -> frozenset:
    raw = entry.get("recommendation_ids", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError(
            "medication recommendation code entry recommendation_ids must be a list"
        )
    return frozenset(raw)


def _row_from_group(text: str, group: dict, map_status: str | None) -> dict:
    tags = _agreed_tags(group["recs"])
    row: dict = {
        "text": text,
        "count": len(group["recs"]),
        "sources": group["sources"],
        "drugs": group["drugs"],
        "populations": group["populations"],
    }
    if tags is not None:
        for key in TAG_KEYS:
            row[key] = tags[key]
    row["recommendation_ids"] = group["ids"]
    row["alternate_only"] = _alternate_only(tags)
    if map_status:
        row["map_status"] = map_status
    return row


def _retired_row(entry: dict) -> dict:
    raw = entry.get("recommendation_ids", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError(
            "medication recommendation code entry recommendation_ids must be a list"
        )
    return {
        "text": normalize_recommendation_text(entry["text"]),
        "count": 0,
        "sources": [],
        "drugs": [],
        "populations": [],
        "recommendation_ids": list(raw),
        "alternate_only": False,
        "map_status": "retired",
    }


def queue_rows(guidance: dict, map_entries: list) -> list[dict]:
    """One row per sentence still needing a look, plus retired map entries.

    ``map_entries`` is validated with the map loader before any row is built.
    A reviewed or rejected sentence whose ids still match the jar is omitted.
    """
    checked = recommendation_codes._entries({"entries": map_entries})
    groups = _group_recommendations(guidance)
    by_text: dict[str, list[dict]] = {}
    for entry in checked:
        key = normalize_recommendation_text(entry["text"])
        by_text.setdefault(key, []).append(entry)
    present = {text for text, _group in groups}
    rows: list[dict] = []
    for text, group in groups:
        entries = by_text.get(text, [])
        group_ids = frozenset(group["ids"])
        differs = any(_map_ids(entry) != group_ids for entry in entries)
        if entries and not differs:
            continue
        rows.append(_row_from_group(text, group, "ids-changed" if differs else None))
    for entry in checked:
        if normalize_recommendation_text(entry["text"]) not in present:
            rows.append(_retired_row(entry))
    return rows


def load_guidance(jar_path: str) -> dict:
    """The prescribing-guidance object inside a PharmCAT jar."""
    try:
        with zipfile.ZipFile(jar_path) as jar:
            payload = jar.read(GUIDANCE)
    except KeyError as exc:
        raise ValueError(f"{jar_path} has no {GUIDANCE}") from exc
    except zipfile.BadZipFile as exc:
        raise ValueError(f"could not read {jar_path} as a jar: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"could not read {jar_path}: {exc}") from exc
    try:
        guidance = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{GUIDANCE} is not JSON: {exc}") from exc
    if not isinstance(guidance, dict):
        raise ValueError(f"{GUIDANCE} must be an object")
    return guidance


def load_map(path: Path) -> list:
    """The shipped map's entries, validated by the loader. Read only."""
    try:
        table = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"medication recommendation map unreadable: {path}: {exc}"
        ) from exc
    return recommendation_codes._entries(table)


def _drug_recommendations(node: object, found: list[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "drugRecommendation":
                # Warfarin's CPIC annotation carries null: the dose is a
                # flowchart, so there is no sentence to match. Any other
                # non-text value is a conversion error.
                if value is None:
                    continue
                if not isinstance(value, str):
                    raise ValueError("a drugRecommendation is not text")
                found.append(value)
            else:
                _drug_recommendations(value, found)
    elif isinstance(node, list):
        for item in node:
            _drug_recommendations(item, found)


def report_mismatches(path: str, known: set[str]) -> list[str]:
    """Report sentences that are not a converted guidance sentence.

    Each string is unescaped before whitespace normalization, the same
    unescape ``plain_text_from_html`` already applied to the jar HTML.
    ``known`` is that plain text. A null recommendation is not a sentence.
    """
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read the report: {exc}") from exc
    found: list[str] = []
    _drug_recommendations(report, found)
    missing: list[str] = []
    seen: set[str] = set()
    for raw in found:
        key = normalize_recommendation_text(unescape(raw))
        if key in known or key in seen:
            continue
        seen.add(key)
        missing.append(key)
    return missing


def _queue_out(raw: str) -> Path:
    """A file under this repo's dev-notes/. Anything else is refused."""
    allowed = (ROOT / "dev-notes").resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    target = candidate.resolve()
    if target == allowed or allowed not in target.parents:
        raise ValueError(f"--out may write only under {allowed}, not {raw}")
    return target


def _alternative_only_row(row: dict) -> bool:
    return (
        row.get("alternateDrugAvailable") is True
        and row.get("dosingInformation") is False
        and row.get("otherPrescribingGuidance") is False
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Print the medication recommendation review queue. "
            "Does not write the map or a LOINC code."
        )
    )
    parser.add_argument("jar", help="pharmcat.jar")
    parser.add_argument(
        "--alternative-only",
        action="store_true",
        help="keep a row only when alternateDrugAvailable is the only true tag",
    )
    parser.add_argument(
        "--report",
        help=(
            "report.json; every drugRecommendation must match converted guidance text"
        ),
    )
    parser.add_argument(
        "--out",
        help="write the queue here, only under dev-notes/; default is stdout",
    )
    args = parser.parse_args(argv)
    try:
        guidance = load_guidance(args.jar)
        entries = load_map(recommendation_codes.TABLE)
        rows = queue_rows(guidance, entries)
        if args.report:
            known = {text for text, _group in _group_recommendations(guidance)}
            missing = report_mismatches(args.report, known)
            if missing:
                print(
                    f"{len(missing)} report recommendation(s) do not match "
                    "converted guidance text:",
                    file=sys.stderr,
                )
                for text in missing:
                    print(text, file=sys.stderr)
                return 1
        if args.alternative_only:
            rows = [row for row in rows if _alternative_only_row(row)]
        payload = json.dumps(rows, indent=2, ensure_ascii=False) + "\n"
        if args.out:
            path = _queue_out(args.out)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload, encoding="utf-8")
        else:
            sys.stdout.write(payload)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        ValueError,
        zipfile.BadZipFile,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
