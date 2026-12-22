"""Plain-text key for a medication recommendation.

The key is the sentence the report already carries. HTML entities are
unescaped, the ends are stripped, and every whitespace run becomes one space.
Guideline HTML becomes that same sentence. ``plain_text_from_html`` unescapes
the jar HTML once. ``code_for`` unescapes the report sentence the same way
and does not unescape that HTML again.

``code_for`` returns a LOINC answer only when a reviewed row's normalized text
is that same sentence. The shipped map is ``config/medication_recommendation_codes.json``.
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from html import unescape
from pathlib import Path

_BREAK_TAGS = ("<br>", "</p>", "</li>", "</ol>", "</ul>")
_REMAINING_TAG = re.compile(r"<[^>]*>")
_WHITESPACE_RUN = re.compile(r"\s+")


def normalize_recommendation_text(text: str) -> str:
    """Strip the ends and replace every whitespace run with one space."""
    return _WHITESPACE_RUN.sub(" ", text.strip())


def plain_text_from_html(html: str) -> str:
    """Turn recommendation HTML into the plain sentence the report carries.

    ``<br>``, ``</p>``, ``</li>``, ``</ol>``, and ``</ul>`` become spaces.
    The remaining tags are removed, entities are unescaped, and the result
    is the recommendation text key.
    """
    text = html
    for tag in _BREAK_TAGS:
        text = text.replace(tag, " ")
    text = _REMAINING_TAG.sub("", text)
    return normalize_recommendation_text(unescape(text))


logger = logging.getLogger(__name__)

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
    """Every row, validated before any sentence is looked up."""
    if not isinstance(table, dict):
        raise ValueError("medication recommendation code table must be an object")
    entries = table.get("entries")
    if not isinstance(entries, list):
        raise ValueError("medication recommendation code table needs an entries list")
    for entry in entries:
        _validate_entry(entry)
    return entries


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
    The report sentence is unescaped, then whitespace-normalized. A reviewed
    row copied from the queue is already plain text, so its text is not
    unescaped again. Every entry is validated before the lookup, so a bad row
    fails even when this sentence does not match it.
    """
    if table is None:
        table = _loaded_table()
        if table is None:
            return None
    key = normalize_recommendation_text(unescape(text))
    for entry in _entries(table):
        if entry["status"] != "reviewed":
            continue
        if normalize_recommendation_text(entry["text"]) != key:
            continue
        return {"code": entry["loinc"], "display": _ANSWERS[entry["loinc"]]}
    return None
