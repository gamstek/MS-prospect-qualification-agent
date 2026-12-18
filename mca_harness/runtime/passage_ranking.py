"""Bounded passage retrieval within one retained original."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from .hybrid_retrieval import score_hybrid
from .local_embedding import local_embedding
from .reading_passages import Passage, passage_body

# Query aliases and concrete original-text cues serve different purposes. A heading or a
# section that merely repeats the investigation topics does not cover a dimension.
_AXES = tuple(
    (re.compile(query, re.IGNORECASE), re.compile(evidence, re.IGNORECASE))
    for query, evidence in (
        (
            r"方向(?:契合)?|材料|制样|制备|表征|合成|materials?|synthesis|characteri[sz]ation",
            (
                r"制(?:备了|备工艺|样参数|得)|合成了|烧结|沉积得到|衍射|实物表征|"
                r"\b(?:prepared|fabricated|synthesi[sz]ed|diffraction|characteri[sz]ed)\b"
            ),
        ),
        (
            r"购买力|设备费|经费|预算|资金|拨款|\b(?:budget|funding)\b",
            (
                r"获批[\w ]{0,12}(?:经费|拨款)|核定经费|到账|专项拨款|"
                r"(?:预算|经费|设备费|限价)[^。\n]{0,20}\d|"
                r"\b(?:awarded funding|allocated|earmarked)\b"
            ),
        ),
        (
            r"痛点|积压|排队|瓶颈|周转|复测|\b(?:backlog|turnaround|bottleneck)\b",
            (
                r"待检|工单积压|放行延误|(?:排队|等待|周转|积压)[^。\n]{0,16}(?:\d|[数几多]周)|"
                r"(?:复测|返工)[^。\n]{0,14}(?:\d|占比)|"
                r"\b(?:queue times?|turnaround time|pending tests)\b"
            ),
        ),
        (
            r"自动化|数字化|机器人|进样|手工|在用系统|\b(?:automation|digitali[sz]ation|autosamplers?)\b",
            (
                r"(?:已启用|在用|投运|自动|机器人)[^。\n]{0,16}(?:进样|工作站|识别|录入|采集|控制|运行)|"
                r"人工录入|扫码登记|\b(?:autosampler|robotic loading|deployed lims)\b"
            ),
        ),
        (
            (
                r"意愿|紧迫|招标|采购(?!预算|经费|金额|资金|限价)|窗口|试点安排|"
                r"\b(?:tender|urgency|deadline|purchase intent)\b"
            ),
            (
                r"立项批复|试点排期|采购意向已|签署(?:了)?(?:合同|订单)|"
                r"(?:投标|申报|交付|上线)[^。\n]{0,14}(?:截止|期限)|"
                r"\b(?:bid deadline|signed contract|pilot schedule|tender issued)\b"
            ),
        ),
        (
            r"集成|接口|联网|对接|导出|兼容|载具|\b(?:integration|interface|interop\w*)\b",
            (
                r"\b(?:opc\s*ua|rest api|modbus|webhook)\b|"
                r"(?:接口|对接)[^。\n]{0,18}(?:字段|协议|兼容|适配|联调)|"
                r"(?:导出|回传)[^。\n]{0,18}(?:文件|格式|字段|csv)|载具尺寸"
            ),
        ),
        (
            (
                r"合规|权限|数据(?:安全|权属|留存)|审计|内网部署|"
                r"\b(?:compliance|audit|data security)\b"
            ),
            (
                r"分级授权|访问控制|审计(?:日志|留存|记录)|禁止外传|仅限内网|数据权属[^。\n]{0,12}归|"
                r"\b(?:access control|audit logs?|retention policy|on[- ]premises)\b"
            ),
        ),
    )
)
_EXCLUDED_SECTION = re.compile(
    r"参考文献|\breferences\b|bibliography|栏目导航|目录|^contents$", re.IGNORECASE
)
_NON_EVIDENCE_LINE = re.compile(
    r"^\s*(?:栏目导航|导航|目录|关键词|keywords|contents)\s*[：:]", re.IGNORECASE
)
_TABLE_LINE = re.compile(
    r"^.*(?:\|.*\||\t.*\t|单位\s*[:：]\s*(?:人民币)?[万亿千]?元)", re.MULTILINE
)
_MAX_CANDIDATES = 16
_MODEL_EXCERPT_CHARS = 480
_LOG = logging.getLogger(__name__)


def _is_single_original(ranked: list[Passage], text: str, document_id: str) -> bool:
    owners = set()
    previous_end = 0
    for span in sorted(ranked, key=lambda item: item.start):
        if not previous_end <= span.start < span.end <= len(text):
            return False
        previous_end = span.end
        owner, separator, suffix = span.passage_id.rpartition(":")
        if document_id or separator:
            if suffix != f"{span.start}-{span.end}" or not owner:
                return False
            owners.add(owner)
        else:
            owners.add("")
    return len(owners) == 1 and (not document_id or owners == {document_id})


def _recall(
    pool: list[Passage],
    fixed: list[Passage],
    text: str,
    axes: list[re.Pattern[str]],
) -> tuple[dict[Passage, dict[int, int]], list[Passage]]:
    """Keep each dimension's rule lead and a late match, plus overall rule leads."""
    hits: dict[Passage, dict[int, int]] = {}
    leads: dict[int, Passage] = {}
    late: dict[int, Passage] = {}
    for span in [*pool, *fixed]:
        if _EXCLUDED_SECTION.search(span.section):
            hits[span] = {}
            continue
        body, offset = passage_body(span, text)
        matches = {}
        for line in body.splitlines(keepends=True):
            if not _NON_EVIDENCE_LINE.match(line):
                for axis, pattern in enumerate(axes):
                    if axis not in matches and (match := pattern.search(line)):
                        matches[axis] = offset + match.start()
                        if span not in fixed:
                            leads.setdefault(axis, span)
                            if axis not in late or span.start > late[axis].start:
                                late[axis] = span
            offset += len(line)
        hits[span] = matches
    shortlist = list(dict.fromkeys([*leads.values(), *late.values(), *pool[:2]]))
    return hits, shortlist[:_MAX_CANDIDATES]


def rerank_passages(
    ranked: list[Passage],
    text: str,
    question: str,
    limit: int,
    *,
    document_id: str = "",
    protected: Sequence[Passage] = (),
) -> list[Passage]:
    """Promote affordable dimension coverage with one bounded local E5 batch.

    Args:
        ranked: Rule-ranked spans from one original, with stable IDs and offsets.
        text: The retained original, used verbatim for all selected spans.
        question: Current reading question. Only matching dimensions compete.
        limit: Available characters for passages from this original.
        document_id: Owner expected by the context packer.
        protected: Strong baseline spans to retain ahead of recalled candidates.

    Returns:
        A permutation with the protected and promoted spans first. Unavailable or
        invalid inference, unsafe spans and ties without coverage gains retain rule order.
    """
    if (
        len(ranked) < 3
        or sum(s.end - s.start for s in ranked) <= limit
        or _TABLE_LINE.search(text)
        or not _is_single_original(ranked, text, document_id)
        or not set(protected).issubset(ranked)
    ):
        return ranked
    axes = [evidence for query, evidence in _AXES if query.search(question)]
    if not axes:
        return ranked
    fixed = list(dict.fromkeys([ranked[0], *protected]))
    room = limit - sum(span.end - span.start for span in fixed)
    pool = [
        span
        for span in ranked
        if span not in fixed
        and span.end - span.start <= room
        and not _EXCLUDED_SECTION.search(span.section)
    ]
    if len(pool) < 2:
        return ranked
    hits, shortlist = _recall(pool, fixed, text, axes)
    covered = {axis for span in fixed for axis in hits[span]}
    if len(covered) == len(axes) or (
        len(axes) > 1 and not any(hits[span].keys() - covered for span in shortlist)
    ):
        return ranked
    try:
        embed = local_embedding()
    except Exception as exc:  # noqa: BLE001 - optional provider initialization.
        _LOG.debug("Passage embedding unavailable (%s)", type(exc).__name__)
        return ranked
    if embed is None:
        return ranked

    excerpts = []
    for span in shortlist:
        # Align the model window to the first sought signal even late in a long chunk.
        signal = min(hits[span].values(), default=span.start)
        start = max(span.start, signal - 80)
        excerpts.append(text[start : min(span.end, start + _MODEL_EXCERPT_CHARS)])
    scored = score_hybrid(question, excerpts, embed=embed)
    if scored[0].embedding_status != "provided":
        return ranked
    scores = dict(zip(shortlist, scored))
    chosen: list[Passage] = []
    while affordable := [
        span for span in shortlist if span not in chosen and span.end - span.start <= room
    ]:
        best = max(
            affordable,
            key=lambda span: (
                len(hits[span].keys() - covered),
                scores[span].embedding_cosine,
                scores[span].rrf_score,
            ),
        )
        gain = hits[best].keys() - covered
        if not gain:
            # For a single field, retain semantic recall for prose without curated cues.
            if len(axes) == 1 and not covered and len(affordable) > 1:
                semantic = sorted(affordable, key=lambda span: -scores[span].rrf_score)
                if scores[semantic[0]].rrf_score > scores[semantic[1]].rrf_score:
                    chosen.append(semantic[0])
            break
        chosen.append(best)
        covered.update(gain)
        room -= best.end - best.start
    if not chosen:
        return ranked
    _LOG.debug("Promoted %d spans covering %d requested dimensions", len(chosen), len(covered))
    selected = {*fixed, *chosen}
    return [*fixed, *chosen, *(span for span in ranked if span not in selected)]
