"""检索查询卫生检查。

发现层只在"标题+摘要"上做相关性闸门，而闸门要求命中对象本人（学术轨）或
执行单位。因此一条不含对象名、或模板槽位被渲染成空串的查询，召回的多是
单位级页面，随后会被整批拒绝——查询与闸门互相保证零命中。

本模块在查询发出之前做确定性修补：

* 去掉渲染失败留下的空槽位（``“”``、``""``、``（）``、``{sample}`` 等）；
* 合并重复空白；
* 查询里没有任何对象名时补上对象名（中文查询补规范名，英文查询补非中文别名）；
* 中文查询缺执行单位时补上单位名。

修补后仍为空则返回空串，由调用方把该动作判为无效并换卡，而不是发出去白跑。
"""

from __future__ import annotations

import re

_EMPTY_QUOTED = re.compile(r"[“\"'‘「『]\s*[”\"'’」』]")
_EMPTY_BRACKETS = re.compile(r"(?:（\s*）|\(\s*\)|【\s*】|\[\s*\]|《\s*》|〔\s*〕)")
_UNFILLED_SLOT = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
_FULLWIDTH_SLASH = re.compile(r"／+")
_RUNS_OF_SPACE = re.compile(r"[ \t\u3000]{2,}")
_WORD = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")
_TOKEN_SPLIT = re.compile(r'“[^”]+”|"[^"]+"|\S+')
_OUTER_QUOTES = "\"'“”‘’「」『』"

#: 查询长度上限：过长的布尔式在中英文搜索引擎上召回极低。
MAX_QUERY_CHARS = 240


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in str(text or ""))


def _squash(text: str) -> str:
    return _RUNS_OF_SPACE.sub(" ", str(text or "")).strip()


def _dedupe_tokens(text: str) -> tuple[str, bool]:
    """Remove duplicate tokens (including quoted vs unquoted duplicates), preserving order."""
    tokens = _TOKEN_SPLIT.findall(text)
    if len(tokens) <= 1:
        return text, False
    kept: list[str] = []
    seen_index: dict[str, int] = {}
    changed = False
    for token in tokens:
        core = token.strip(_OUTER_QUOTES).strip()
        key = core.casefold()
        if not key:
            changed = True
            continue
        if key in seen_index:
            changed = True
            prev_idx = seen_index[key]
            # Prefer keeping the quoted form when a bare and quoted duplicate collide.
            if (token != core) and (kept[prev_idx] == kept[prev_idx].strip(_OUTER_QUOTES)):
                kept[prev_idx] = token
            continue
        seen_index[key] = len(kept)
        kept.append(token)
    if not changed:
        return text, False
    return " ".join(kept), True


def clean_rendered_query(query: str) -> tuple[str, tuple[str, ...]]:
    """Clean rendered template artifacts without mutating subject/unit anchors.

    Removes empty quotes/brackets/unfilled slots, replaces full-width slashes
    ``／`` with spaces, and deduplicates repeated query terms.
    """
    tags: list[str] = []
    cleaned = str(query or "").strip()
    if not cleaned:
        return "", ("empty",)

    for pattern, tag in (
        (_EMPTY_QUOTED, "empty_slot_removed"),
        (_EMPTY_BRACKETS, "empty_bracket_removed"),
        (_UNFILLED_SLOT, "unfilled_slot_removed"),
        (_FULLWIDTH_SLASH, "fullwidth_slash_removed"),
    ):
        replaced = pattern.sub(" ", cleaned)
        if replaced != cleaned:
            tags.append(tag)
            cleaned = replaced
    cleaned = _squash(cleaned)
    if not cleaned:
        return "", (*tags, "empty")

    deduped, removed = _dedupe_tokens(cleaned)
    if removed:
        tags.append("duplicate_term_removed")
        cleaned = _squash(deduped)
    if not cleaned:
        return "", (*tags, "empty")
    return cleaned, tuple(tags)


def sanitize_search_query(
    query: str,
    *,
    names: tuple[str, ...] | list[str] = (),
    unit: str = "",
) -> tuple[str, tuple[str, ...]]:
    """Return ``(query, tags)``; an empty query means the action must not run.

    ``tags`` is a short, stable audit trail of what was rewritten.
    """
    cleaned, base_tags = clean_rendered_query(query)
    tags = list(base_tags)
    if not cleaned:
        return "", tuple(tags)

    subject_names = [str(name).strip() for name in names if str(name or "").strip()]
    folded = cleaned.casefold()
    if subject_names and not any(name.casefold() in folded for name in subject_names):
        # 中文查询补规范名；英文查询优先补不含中日韩字的别名，避免中英混排。
        candidate = ""
        if has_cjk(cleaned):
            candidate = subject_names[0]
        else:
            candidate = next((name for name in subject_names if not has_cjk(name)), "")
        if candidate:
            tags.append("subject_prepended")
            cleaned = _squash(f"{candidate} {cleaned}")
            folded = cleaned.casefold()

    unit_value = str(unit or "").strip()
    if unit_value and has_cjk(cleaned) and unit_value.casefold() not in folded:
        tags.append("unit_prepended")
        cleaned = _squash(f"{unit_value} {cleaned}")

    cleaned = cleaned[:MAX_QUERY_CHARS].strip()
    if not cleaned or not _WORD.search(cleaned):
        return "", (*tags, "empty")
    return cleaned, tuple(tags)


__all__ = ["MAX_QUERY_CHARS", "clean_rendered_query", "has_cjk", "sanitize_search_query"]
