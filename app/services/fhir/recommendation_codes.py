"""LOINC codes for medication recommendations, from a reviewed map.

``code_for`` answers only when a reviewed row of
``config/medication_recommendation_codes.json`` holds the recommendation's sentence,
compared as ``plain_text_from_html`` reads it: tags stripped, entities unescaped,
whitespace collapsed. That function built the map's keys from the PharmCAT jar's
guidance HTML, and PharmCAT's report keeps that HTML but for <p> and </p>, so the
sentence it writes into a report (lists included) reads as the same key.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from functools import lru_cache
from html import unescape
from pathlib import Path

logger = logging.getLogger(__name__)

# Tags that end or start a line of text, whichever side of them the words are on.
_BLOCK_TAG = re.compile(
    r"</?(?:p|br|ul|ol|li|table|thead|tbody|tr|td|th)\b[^>]*>", re.IGNORECASE
)
_REMAINING_TAG = re.compile(r"<[^>]*>")
_WHITESPACE_RUN = re.compile(r"\s+")


def normalize_recommendation_text(text: str) -> str:
    """Strip the ends and replace every whitespace run with one space."""
    return _WHITESPACE_RUN.sub(" ", text.strip())


def plain_text_from_html(html: str) -> str:
    """Turn recommendation HTML into the plain sentence the report carries.

    A line break, a paragraph, a list or its items, and a table or its rows and cells
    become spaces, so list items and table cells do not run together. The
    remaining tags (links, emphasis, superscripts) are removed, then entities are
    unescaped (in that order, so an escaped ``&lt;`` is text and not the start of a
    tag), and the result is the recommendation text key.
    """
    text = _BLOCK_TAG.sub(" ", html)
    text = _REMAINING_TAG.sub("", text)
    return normalize_recommendation_text(unescape(text))


TABLE = (
    Path(__file__).resolve().parents[3]
    / "config"
    / "medication_recommendation_codes.json"
)

# LOINC LL4049-4 answers. Version 2.83.
_ANSWERS = {
    "LA26421-0": "Consider alternative medication",
    "LA26422-8": "Decrease dose",
    "LA26423-6": "Increase dose",
    "LA26424-4": "Use caution",
    "LA26425-1": "Normal response expected",
}


def _validate_entry(entry: object) -> None:
    """Raise ValueError when a row cannot be a reviewed or rejected decision."""
    if not isinstance(entry, dict):
        raise ValueError("medication recommendation code entry must be an object")
    if not isinstance(entry.get("text"), str):
        raise ValueError("medication recommendation code entry needs text")
    status = entry.get("status")
    if status not in ("reviewed", "rejected"):
        raise ValueError(
            "medication recommendation code status must be reviewed or rejected, "
            f"not {status!r}"
        )
    loinc = entry.get("loinc")
    has_code = loinc is not None and loinc != ""
    if status == "rejected":
        if has_code:
            raise ValueError("a rejected recommendation code row must not carry a code")
        return
    if not has_code:
        raise ValueError("a reviewed recommendation code row needs a LOINC code")
    if loinc not in _ANSWERS:
        raise ValueError(
            f"LOINC code {loinc!r} is not one of the five medication answers"
        )
    if "display" in entry and entry["display"] != _ANSWERS[loinc]:
        raise ValueError(
            f"reviewed recommendation display {entry['display']!r} "
            f"is not the LOINC answer for {loinc}"
        )


def _entries(table: object) -> list:
    """Every row, validated before any sentence is looked up. Two rows may not hold
    the same sentence: a rejected row would otherwise be overridden by a reviewed one.
    """
    if not isinstance(table, dict):
        raise ValueError("medication recommendation code table must be an object")
    entries = table.get("entries")
    if not isinstance(entries, list):
        raise ValueError("medication recommendation code table needs an entries list")
    seen = set()
    for entry in entries:
        _validate_entry(entry)
        key = normalize_recommendation_text(entry["text"])
        if key in seen:
            raise ValueError(
                "two medication recommendation code rows hold the same sentence: "
                f"{key[:60]!r}"
            )
        seen.add(key)
    return entries


def decisions_sha256(entries: list) -> str:
    """A digest of every row's sentence, status and code: what the owner's sign-off
    covered (the table's ``review`` block). A test compares it with the table's own, so
    a changed decision cannot pass unnoticed."""
    rows = sorted(
        [
            normalize_recommendation_text(entry["text"]),
            entry["status"],
            entry.get("loinc") or "",
        ]
        for entry in entries
    )
    blob = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _loaded_table() -> dict | None:
    """The shipped map. A file that cannot be read leaves every sentence uncoded,
    and says so once."""
    try:
        loaded = json.loads(TABLE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError) as exc:
        logger.warning(
            f"No medication recommendation codes in the FHIR export: {TABLE} unreadable: {exc}"
        )
        return None
    return loaded


def code_for(text: str, table: dict | None = None) -> dict | None:
    """The LOINC answer for this sentence, or None when no reviewed row matches.

    ``table`` supplies the map in tests. ``None`` loads the shipped file once.
    The sentence is read as the map's keys were built (``plain_text_from_html``): give
    it as PharmCAT wrote it, not already unescaped, or an escaped ``&lt;`` reads as a
    tag. A reviewed row copied from the queue is already plain text, so its text is
    only whitespace-normalized. Every entry is validated before the lookup, so a bad
    row fails even when this sentence does not match it.
    """
    if table is None:
        table = _loaded_table()
        if table is None:
            return None
    key = plain_text_from_html(text)
    for entry in _entries(table):
        if entry["status"] != "reviewed":
            continue
        if normalize_recommendation_text(entry["text"]) != key:
            continue
        return {"code": entry["loinc"], "display": _ANSWERS[entry["loinc"]]}
    return None
