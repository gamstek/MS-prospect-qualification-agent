"""Resolve academic website quotes against the original slices sent to the reader."""

from __future__ import annotations

import re
from collections.abc import Sequence

_HAN = r"[\u3400-\u9fff]"
_HAN_GAP = rf"(?<={_HAN})(?={_HAN})"
_HORIZONTAL = r"[ \u00a0\u3000]"
_MODEL_GAP = re.compile(rf"{_HORIZONTAL}*(?:\r\n?|\n){_HORIZONTAL}*|{_HORIZONTAL}+")
_HAN_SPACE = re.compile(rf"(?<={_HAN}) (?={_HAN})")


def align_news_citation(parts: Sequence[dict], quote: object) -> tuple[dict[str, str] | None, str]:
    """Return a visible raw quote and its 1-based original character position.

    Exact substrings keep their existing precedence. Layout recovery never
    crosses a retained line boundary because the HTML extractor represents both
    paragraph breaks and BR elements with newlines. Overlapping shown excerpts
    may contain the same original position and are counted once.
    """
    if not isinstance(quote, str) or not quote.strip():
        return None, "not_visible"
    for part in parts:
        offset = part["text"].find(quote)
        if offset >= 0:
            return {"quote": quote, "locator": f"正文字符 {part['start'] + offset + 1}"}, ""

    compact = _HAN_SPACE.sub("", _MODEL_GAP.sub(" ", quote.strip()))
    if not compact or "  " in compact or any(char.isspace() and char != " " for char in compact):
        return None, "not_visible"
    # A model wrap may replace a space, or fall between two Han characters.
    # Source spaces within Latin words/numbers and all punctuation stay intact.
    tokens = re.split(rf"( |{_HAN_GAP})", compact)
    pattern = re.compile(
        "".join(
            re.escape(token) if index % 2 == 0 else _HORIZONTAL + ("+" if token else "*")
            for index, token in enumerate(tokens)
        )
    )
    found: set[tuple[int, str]] = set()
    for part in parts:
        body = part["text"]
        offset = 0
        while (match := pattern.search(body, offset)) is not None:
            offset = match.start() + 1
            found.add((part["start"] + match.start(), match[0]))
            if len(found) > 1:
                return None, "ambiguous"
    if found:
        start, original = found.pop()
        return {"quote": original, "locator": f"正文字符 {start + 1}"}, ""
    return None, "not_visible"
