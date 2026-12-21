"""Plain-text key for a medication recommendation.

The key is the sentence the report already carries: the ends are stripped and
every whitespace run becomes one space. Guideline HTML becomes that same
sentence, with no other rewriting.
"""

from __future__ import annotations

import re
from html import unescape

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
