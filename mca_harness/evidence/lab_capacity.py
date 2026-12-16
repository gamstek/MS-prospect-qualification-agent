"""Separate production statistics from cited laboratory operating evidence."""

from __future__ import annotations

import re
from collections.abc import Sequence

from .. import util

PAIN_PRODUCTION_CAPACITY = "PAIN_PRODUCTION_CAPACITY"

_PRODUCTION = re.compile(
    r"产能|产销|产量|产值|销量|销售量|库存量|年产|产线|生产(?!基地)|"
    r"生产基地.{0,6}利用率|吨[/每]年|吨·年-1|"
    r"(?:production|manufacturing)(?:capacity|line|output|volume)|tonnes?/(?:year|yr)",
    re.I,
)
_LAB = re.compile(
    r"实验室|试验室|实验设备|试验设备|仪器|样品|试样|制样|送样|送检|检测|检验|"
    r"测量|表征|复测|返测|上机|化验|质检|签核|批次放行|laboratory|samples?|instruments?",
    re.I,
)
_BURDEN = re.compile(
    r"排队|积压|等待|延误|瓶颈|耗时|工时|周转|利用率|复测|返测|吞吐|重复操作|"
    r"backlog|queue|waitingtime|turnaround|utili[sz]ation",
    re.I,
)
_SPARE = re.compile(r"余量充足|富余|空闲|(?:无|无需|没有|未出现)(?:排队|等待|积压|瓶颈|困难)")
_UNOBSERVED = re.compile(r"未披露|未报告|未提供|未统计|未记录|暂无数据|尚待核实")
_NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?%?")
_BOUNDARY = re.compile(r"[。;!?\r\n]|,(?!\d)")


def _production_row(source: str, excerpt: str) -> bool:
    """Look just outside a clipped cell or row for omitted production labels."""
    start = source.find(excerpt)
    if start < 0:
        return False
    end = start + len(excerpt)
    # A preceding table heading may span several columns. Never use adjacent
    # observations to establish the claim or cross sentence boundaries.
    before = re.split(r"[。;!?]", source[max(0, start - 120) : start])[-1]
    after = re.split(r"[。;!?]", source[end : end + 24])[0]
    return bool(_PRODUCTION.search(before + excerpt + after))


def _lab_clause(clause: str, level: int) -> bool:
    if not _LAB.search(clause) or _PRODUCTION.search(clause) or _UNOBSERVED.search(clause):
        return False
    if level == 0:
        return bool(_SPARE.search(clause))
    if level == 1 and re.search(r"预约|须知|操作规程", clause):
        return True
    if _SPARE.search(clause) or not _BURDEN.search(clause):
        return False
    return level < 4 or bool(_NUMBER.search(clause))


def _lab_clauses(part: str, level: int) -> list[str]:
    return [
        util.norm_text(clause)
        for clause in _BOUNDARY.split(util.nfkc(part))
        if _lab_clause(util.norm_for_match(clause), level)
    ]


def lab_capacity_evidence(
    text: str, passages: Sequence[str], fact: str, *, level: int
) -> str | None:
    """Isolate laboratory observations when production data are cited.

    Args:
        text: Archived original, used only to resolve abbreviated table rows.
        passages: Individually located quotations from the same original.
        fact: Proposed assertion, checked for figures borrowed from the table.
        level: Existing rubric level, including zero for counterevidence.

    Returns:
        None for unrelated evidence, an empty string for manual review, or
        independently grounded lab clauses to pass through the usual checks.
    """
    excerpts = tuple(util.norm_for_match(part) for part in passages)
    if not any(_PRODUCTION.search(part) for part in excerpts):
        fragments = [
            part
            for part in excerpts
            if re.search(r"\d|利用率|余量|负荷|百分之", part) and not _LAB.search(part)
        ]
        if not fragments:
            return None
        source = util.norm_for_match(text)
        if not any(_production_row(source, part) for part in fragments):
            return None

    # A separate mention of a lab, inventory or rule cannot supply the subject
    # for a production percentage. Keep each observation within its own quote.
    observations = [clause for part in passages for clause in _lab_clauses(part, level)]
    assertion = util.norm_for_match(fact)
    if _PRODUCTION.search(assertion):
        assertion = util.norm_for_match("。".join(_lab_clauses(fact, level)))
        if not assertion:
            return ""
    numbers = set(_NUMBER.findall(assertion))
    matches = []
    for clause in observations:
        value = util.norm_for_match(clause)
        if "利用率" in assertion and "利用率" not in value:
            continue
        if numbers <= set(_NUMBER.findall(value)):
            matches.append(clause)
    return "。\n".join(matches)
