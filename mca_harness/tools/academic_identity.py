"""Author-name matching and discovery hints for scholarly queries."""

from __future__ import annotations

import ctypes
import ctypes.util
import functools
import re
import sys
from typing import TYPE_CHECKING, Iterable

from .. import util

if TYPE_CHECKING:
    from ..domain import ObservationItem

_ROMANIZED_NAME = re.compile(r"[A-Z][A-Za-z.’'-]*(?: [A-Z][A-Za-z.’'-]*){1,3}")
_HAN_NAME = re.compile(r"[\u3400-\u9fff]{2,4}")
_COMPOUND_SURNAMES = frozenset(("欧阳", "太史", "端木", "上官", "司马", "东方", "独孤", "南宫", "万俟", "闻人",
                                "夏侯", "诸葛", "尉迟", "公羊", "赫连", "澹台", "皇甫", "宗政", "濮阳", "公冶",
                                "长孙", "慕容", "司徒", "司空", "令狐", "宇文", "闾丘", "申屠", "公孙", "轩辕"))
_UTF16 = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"


@functools.lru_cache(maxsize=1)
def _icu_transliteration():
    """Load the host's ICU C API without adding a Python package dependency."""
    if sys.platform == "win32":
        candidates = ("icu.dll", "icuin.dll")
    else:
        candidates = (ctypes.util.find_library("icui18n"), ctypes.util.find_library("icucore"))
    uchar_ptr = ctypes.POINTER(ctypes.c_uint16)
    integer_ptr = ctypes.POINTER(ctypes.c_int32)
    for candidate in filter(None, candidates):
        try:
            # Windows resolves the ICU DLL from System32, outside the worktree.
            library = (ctypes.CDLL(candidate, winmode=0x800) if sys.platform == "win32"
                       else ctypes.CDLL(candidate))
            version = re.search(r"\.so\.(\d+)", candidate)
            suffixes = ("", "_" + version[1]) if version else ("",)
            for suffix in suffixes:
                open_rule = getattr(library, f"utrans_openU{suffix}", None)
                transform = getattr(library, f"utrans_transUChars{suffix}", None)
                close_rule = getattr(library, f"utrans_close{suffix}", None)
                if not (open_rule and transform and close_rule):
                    continue
                open_rule.restype = ctypes.c_void_p
                open_rule.argtypes = (uchar_ptr, ctypes.c_int32, ctypes.c_int32, uchar_ptr,
                                      ctypes.c_int32, ctypes.c_void_p, integer_ptr)
                transform.restype = close_rule.restype = None
                transform.argtypes = (ctypes.c_void_p, uchar_ptr, integer_ptr, ctypes.c_int32,
                                      ctypes.c_int32, integer_ptr, integer_ptr)
                close_rule.argtypes = (ctypes.c_void_p,)
                return open_rule, transform, close_rule
        except OSError:
            continue
    return None


def _icu_pinyin_syllables(canonical_name: str) -> tuple[str, ...] | None:
    """Transliterate a Han personal name into ASCII pinyin syllables via host ICU."""
    name = util.norm_text(canonical_name)
    if not _HAN_NAME.fullmatch(name):
        return None
    functions = _icu_transliteration()
    if functions is None:
        return None
    open_rule, transform, close_rule = functions
    rule = "Han-Latin/Names; Latin-ASCII".encode(_UTF16)
    rule_buffer = (ctypes.c_uint16 * (len(rule) // 2)).from_buffer_copy(rule)
    status = ctypes.c_int32()
    transliterator = open_rule(rule_buffer, len(rule_buffer), 0, None, 0, None, ctypes.byref(status))
    if not transliterator:
        return None
    try:
        if status.value > 0:
            return None
        encoded = name.encode(_UTF16)
        buffer = (ctypes.c_uint16 * 64)()
        ctypes.memmove(buffer, encoded, len(encoded))
        length = ctypes.c_int32(len(encoded) // 2)
        limit = ctypes.c_int32(length.value)
        transform(transliterator, buffer, ctypes.byref(length), len(buffer), 0, ctypes.byref(limit),
                  ctypes.byref(status))
        if status.value > 0 or not 0 < length.value < len(buffer):
            return None
        syllables = ctypes.string_at(buffer, length.value * 2).decode(_UTF16).split()
    finally:
        close_rule(transliterator)
    if len(syllables) != len(name) or not all(re.fullmatch(r"[A-Za-z]+", word) for word in syllables):
        return None
    return tuple(syllables)


def discovery_pinyin_variants(canonical_name: str) -> tuple[str, ...]:
    """Derive general surname-aware romanized query variants for a Han name.

    Produces common scholarly byline formats without any per-person hardcoding:
    joined given name (``Given Surname``), hyphenated multi-syllable given name
    (``G1-G2 Surname``), and space-separated given name (``G1 G2 Surname``).
    """
    name = util.norm_text(canonical_name)
    syllables = _icu_pinyin_syllables(name)
    if not syllables:
        return ()
    surname_size = 2 if len(name) > 2 and name[:2] in _COMPOUND_SURNAMES else 1
    surname_parts = syllables[:surname_size]
    given_parts = syllables[surname_size:]
    surname = "".join(surname_parts).capitalize()
    given_joined = "".join(given_parts).capitalize()
    variants = [f"{given_joined} {surname}"]
    if len(given_parts) >= 2:
        given_hyphen = "-".join(part.capitalize() for part in given_parts)
        given_spaced = " ".join(part.capitalize() for part in given_parts)
        variants.append(f"{given_hyphen} {surname}")
        variants.append(f"{given_spaced} {surname}")
    return tuple(util.distinct_ordered(variants))


def discovery_pinyin_name(canonical_name: str) -> str | None:
    """Derive one surname-aware query spelling. The result is only a retrieval hint."""
    variants = discovery_pinyin_variants(canonical_name)
    return variants[0] if variants else None


def latin_name_variants(name: str) -> tuple[str, ...]:
    """Derive general hyphen/space/joined spelling variants for a romanized name."""
    cleaned = util.norm_text(name).strip()
    if not cleaned or util.has_cjk(cleaned):
        return ()
    parts = [part for part in re.split(r"[\s,，]+", cleaned) if part]
    variants = [cleaned]
    if len(parts) == 2:
        first, second = parts
        if "-" in first:
            segs = [s for s in first.split("-") if s]
            if len(segs) >= 2 and all(s.isalpha() for s in segs):
                variants.append(f"{''.join(segs).capitalize()} {second}")
                variants.append(f"{' '.join(s.capitalize() for s in segs)} {second}")
        if "-" in second:
            segs = [s for s in second.split("-") if s]
            if len(segs) >= 2 and all(s.isalpha() for s in segs):
                variants.append(f"{first} {''.join(segs).capitalize()}")
                variants.append(f"{first} {' '.join(s.capitalize() for s in segs)}")
    elif len(parts) == 3 and all(p.isalpha() and len(p) > 1 for p in parts):
        variants.append(f"{parts[0].capitalize()}-{parts[1].capitalize()} {parts[2]}")
        variants.append(f"{(parts[0] + parts[1]).capitalize()} {parts[2]}")
    return tuple(util.distinct_ordered(variants))


def author_name_keys(name: str, *, fold_hyphens: bool = True) -> set[str]:
    """Normalize name order and, optionally, join complete hyphenated components.

    Args:
        name: A literal name from a query, a byline, or an attributed original.
        fold_hyphens: Also compare the joined spelling of full name segments.
            Disable this when checking which literal forms were queried.

    Returns:
        Name comparison keys that retain all letters and never expand initials.
    """
    normalized = util.norm_for_match(name).casefold()
    if not normalized:
        return set()
    keys = {normalized}
    if util.has_cjk(name):
        return keys
    parts = re.split(r"[\s,，]+", util.norm_text(name).strip())
    reversible = len(parts) == 2 and all(len(part) > 1 for part in parts)
    if reversible:
        keys.add(util.norm_for_match(" ".join(reversed(parts))).casefold())
    if fold_hyphens:
        joined = []
        for part in parts:
            segments = part.split("-")
            complete = len(segments) > 1 and all(len(s) > 1 and s.isalpha() for s in segments)
            joined.append("".join(segments) if complete else part)
        if joined != parts:
            keys.add(util.norm_for_match(" ".join(joined)).casefold())
            if reversible:
                keys.add(util.norm_for_match(" ".join(reversed(joined))).casefold())
        # Also fold 3-part romanized names (e.g. "G1 G2 Surname" <-> "G1G2 Surname").
        if len(parts) == 3 and all(len(p) > 1 and p.isalpha() for p in parts):
            for merged in (
                (parts[0] + parts[1], parts[2]),
                (parts[2], parts[0] + parts[1]),
                (parts[0], parts[1] + parts[2]),
                (parts[1] + parts[2], parts[0]),
            ):
                keys.add(util.norm_for_match(" ".join(merged)).casefold())
    return keys


def author_metadata_lines(rows: Iterable[dict]) -> list[str]:
    """Keep each indexed author's affiliations on the same line for citation."""
    return [f"署名：{row['name']}" +
            (f" | 作者单位：{'、'.join(row['institutions'])}" if row["institutions"] else "")
            for row in rows]


def indexed_author_rows(
    item: ObservationItem, name_keys: set[str], institution_keys: set[str],
) -> tuple[dict, ...]:
    """Return actual index byline rows that bind a name to its own institution."""
    rows = (item.raw or {}).get("authorships") or ()
    return tuple(
        row for row in rows if isinstance(row, dict)
        and author_name_keys(str(row.get("name") or "")) & name_keys
        and institution_keys & {
            util.norm_for_match(unit).casefold() for unit in row.get("institutions") or ()
            if isinstance(unit, str)
        }
    )


def extract_bilingual_author_name(text: str, canonical_name: str,
                                  institution_names: Iterable[str]) -> str | None:
    """Read an unambiguous, directly paired spelling as a search hint.

    The caller checks the origin and the person's affiliation. This function
    requires a known institution label in the source and paired names on one
    line. It does not infer a spelling from initials, citations or transliteration.
    """
    source = util.nfkc(text or "")
    institution_labels = {util.norm_for_match(name) for name in institution_names if name}
    normalized_source = util.norm_for_match(source)
    if not institution_labels or not any(label and label in normalized_source
                                         for label in institution_labels):
        return None
    canonical = util.norm_text(canonical_name)
    if not util.has_cjk(canonical):
        return None
    separators = " \t()[]-/|–—:"
    aliases: dict[str, str] = {}
    for line in source.splitlines():
        line = util.norm_text(line)
        if line.startswith(canonical) and line[len(canonical):][:1] in separators:
            candidate = line[len(canonical):]
        elif line.endswith(canonical) and line[:-len(canonical)][-1:] in separators:
            candidate = line[:-len(canonical)]
        else:
            continue
        name = candidate.strip(separators)
        normalized = util.norm_for_match(name)
        if _ROMANIZED_NAME.fullmatch(name) and normalized not in institution_labels:
            aliases.setdefault(normalized, name)
    return next(iter(aliases.values())) if len(aliases) == 1 else None
