"""Answer chat questions from immutable, independently evaluated research runs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from . import util
from .decision.tiers import representative_scores
from .domain import (
    DIMENSIONS, AccessLevel, Claim, Dimension, DocumentVersion, Entity, Gap, Opportunity,
    OpportunityScore, Run, RunStatus, Support,
)
from .errors import InputError, StoreError
from .reporting.publish import check_original_evidence, reader_source_target
from .store import Store


_READABLE_STATES = {RunStatus.FROZEN, RunStatus.REPORTED, RunStatus.PARTIAL}
_READ_FAILURE = "这次评估的冻结账本暂不可查询。可打开已有报告查看发布时的记录。"
_PAGE = re.compile(r"^(?:PDF\s*)?(?:第\s*)?(\d+)\s*页|^p(?:age)?[.\s]*(\d+)(?!\d)", re.I)
_QUESTION_FILLER = re.compile(
    r"有没有|是否有|是否已|有无|有哪些|为什么|怎么样|怎么|如何|具体|请问|请说明|请列出|一下|"
    r"能不能|能否|是否|什么|哪些|是谁|哪家|根据|相关|明确|已知|还需要|有何|情况|现在|目前|呢|吗"
)
_OVERVIEW = re.compile(r"总体|总览|整体|总结|综合结论|分档|总分|覆盖率|七维|要点|主要发现")
_TERMS = re.compile(r"[a-z\d]+(?:[._/-][a-z\d]+)*|[\u3400-\u9fff]+", re.I)
_IDENTIFIER = re.compile(r"(?<![a-z\d])(?:10\.\d{4,9}/[a-z\d_.-]+|\d{4}\.\d{4,5}|[a-z]+\d+[a-z\d]+)(?![a-z\d])", re.I)
_NAMED_PROGRAM = re.compile(r"创新研究群体|重点研发计划|重大研究计划|重点实验室|青年科学基金|杰出青年科学基金|优秀青年科学基金")
_WINDOW_QUESTION = re.compile(r"窗口|采购|招标|中标|询价|开标|评标|截止|标包|到期|征集")
_ROLE_QUESTION = re.compile(r"谁|哪家|哪一方|哪个(?:团队|平台|单位)|(?:作者|实验|任务)分工|执行方|承担方")
_METHOD_QUESTION = re.compile(r"(?:制样|制备|表征|实测|测量|试验|实验|仪器|测试)")
_ROLE_EVIDENCE = re.compile(r"负责|承担|执行|开展|提供|制备地点|测量地点|样品来源")
_ROLE_UNCERTAINTY = re.compile(r"(?:未见|未载|未说明|待核|无法确认|尚不能确认).{0,30}(?:负责|承担|执行|制样|制备|实测|表征|分工)")
_FUNDING_QUESTION = re.compile(r"基金|经费|资助|专项|预算")


@dataclass(frozen=True)
class _Topic:
    label: str
    terms: tuple[str, ...]
    dimensions: tuple[Dimension, ...]


_TOPICS = (
    _Topic("经费与预算", ("基金", "经费", "资助", "预算", "购买力", "专项", "资金", "研发投入", "营收", "金额"),
           (Dimension.PURCHASING_POWER,)),
    _Topic("项目与合作背景", ("立项", "共建", "合作", "领衔", "财政", "学科布局", "区域", "产业规划", "建设方案"),
           (Dimension.DIRECTION, Dimension.WILLINGNESS, Dimension.PURCHASING_POWER)),
    _Topic("采购窗口与建设意愿", ("采购", "招标", "中标", "询价", "建设", "改造", "意愿", "期限", "窗口", "标包"),
           (Dimension.WILLINGNESS,)),
    _Topic("实验任务与执行归属", ("实验", "制样", "样品制备", "表征", "实测", "论文", "方法", "执行方", "作者", "分工", "实验归属"),
           (Dimension.DIRECTION,)),
    _Topic("主体与方向", ("主页", "身份", "方向", "任职", "团队", "法人", "业务", "主营", "依托"),
           (Dimension.DIRECTION,)),
    _Topic("痛点与实际工序", ("痛点", "候机", "排队", "耗时", "批次", "工序", "周转", "瓶颈", "周期"),
           (Dimension.PAIN,)),
    _Topic("自动化与数字化", ("自动化", "数字化", "条码", "进样", "lims", "eln", "控制脚本", "回写", "数据回传"),
           (Dimension.AUTOMATION,)),
    _Topic("集成与试点", ("试点", "集成", "接口", "接入", "载具", "联调", "设备选型", "设备表"),
           (Dimension.INTEGRATION,)),
    _Topic("合规与数据安全", ("合规", "数据安全", "权限", "数据归属", "审计", "留存", "许可", "隐私", "部署边界"),
           (Dimension.COMPLIANCE,)),
)


@dataclass(frozen=True)
class _Evaluation:
    run: Run
    entity: Entity
    opportunities: dict[str, Opportunity]
    scores: dict[str, OpportunityScore]
    representative: str
    documents: dict[str, DocumentVersion]
    claims: tuple[Claim, ...]
    gaps: tuple[Gap, ...]
    originals: dict[str, str]


def _ledger_version(path: Path) -> tuple[int, int]:
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise InputError(_READ_FAILURE)
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def _citation_minimum(folder: Path) -> int:
    path = folder / "config_snapshot" / "thresholds.v1.json"
    try:
        if path.resolve(strict=True) == path:
            minimum = json.loads(path.read_text(encoding="utf-8"))["report"]["min_quote_chars"]
            if type(minimum) is int and minimum > 0:
                return minimum
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        pass
    return 8  # Historical ledgers predate frozen thresholds in some archives.


def _read_evaluation(run_dir: Path, run_id: str, *, include_originals: bool = False) -> _Evaluation:
    try:
        folder = Path(run_dir).resolve(strict=True)
        ledger = folder / "ledger.sqlite"
        if ledger.resolve(strict=True) != ledger:
            raise InputError(_READ_FAILURE)
        version = _ledger_version(ledger)
        with Store(ledger, frozen_read_only=True) as store:
            run = store.get_run(run_id)
            snapshot = store.latest_snapshot(run_id)
            if (run.status not in _READABLE_STATES or snapshot is None or snapshot.config_digest != run.config_digest
                    or snapshot.evidence_digest != store.evidence_digest(run_id)):
                raise InputError(_READ_FAILURE)
            digest_version = 2 if "view_digest_v2" in snapshot.payload else 1
            digest = snapshot.payload.get(f"view_digest_v{digest_version}")
            if digest and digest != store.frozen_view_digest(run_id, version=digest_version):
                raise InputError(_READ_FAILURE)

            entities = store.list_entities(run_id)
            if len(entities) != 1:
                raise InputError("这份账本需要先选定一个可以独立评估的对象。")
            entity = entities[0]
            opportunities = {o.opportunity_id: o for o in store.list_opportunities(run_id)
                             if o.entity_id == entity.entity_id and o.track == entity.track}
            if not opportunities:
                raise InputError(_READ_FAILURE)
            scores = {}
            for row in snapshot.payload.get("scores") or ():
                score = OpportunityScore.from_dict(row)
                if score.run_id == run_id and score.opportunity_id in opportunities and score.track == entity.track:
                    scores[score.opportunity_id] = score
            if run.status == RunStatus.PARTIAL and not scores:
                raise InputError(_READ_FAILURE)
            representative = representative_scores(scores, opportunities).get(entity.entity_id, next(iter(opportunities)))
            documents = {doc.document_id: doc for doc in store.list_documents(run_id)}
            if (folder / "documents").resolve() != folder / "documents":
                raise InputError(_READ_FAILURE)
            conflicted = {claim_id for key in opportunities for row in store.list_conflicts(key, run_id, status="open")
                          for claim_id in row.claim_ids}
            scoped = [claim for claim in store.list_claims_by_run(run_id, "accepted")
                      if claim.entity_id == entity.entity_id and claim.opportunity_id in opportunities]
            claims = [claim for claim in scoped if claim.claim_id not in conflicted]
            originals = {}
            if include_originals:
                disputed = {claim.document_id for claim in scoped if claim.claim_id in conflicted}
                cutoff = util.parse_date(run.cutoff_date)
                for doc in documents.values():
                    publish_date = util.parse_date(doc.publish_date)
                    if (doc.document_id in disputed or doc.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
                            or (publish_date and cutoff and publish_date > cutoff)):
                        continue
                    try:
                        originals[doc.document_id] = store.get_verified_document_text(doc.document_id)
                    except StoreError:
                        continue

            def read_text(doc_id: str) -> str:
                return originals[doc_id] if doc_id in originals else store.get_verified_document_text(doc_id)

            _, traceable = check_original_evidence(
                claims, documents, read_text=read_text,
                min_quote=_citation_minimum(folder), cutoff=run.cutoff_date,
            )
            traceable_claims = tuple(c for c in claims if c.claim_id in traceable)
            superseded = {c.supersedes for c in traceable_claims if c.supersedes}
            active_claims = tuple(c for c in traceable_claims if c.claim_id not in superseded)
            gaps = tuple(g for g in store.list_gaps(run_id=run_id, status="open") if g.opportunity_id in opportunities)
        if _ledger_version(ledger) != version:
            raise InputError(_READ_FAILURE)
    except (OSError, RuntimeError, StoreError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        raise InputError(_READ_FAILURE) from error
    return _Evaluation(run, entity, opportunities, scores, representative, documents, active_claims, gaps, originals)


def _text(value: str | None, limit: int = 180) -> str:
    safe = escape(util.public_event_text(value, limit), quote=False)
    return re.sub(r"([\\`*_{}\[\]|])", r"\\\1", safe)


def _name(case: _Evaluation) -> str:
    entity = case.entity
    unit = entity.primary_unit or entity.group_name or ""
    if unit and util.norm_for_match(unit).casefold() != util.norm_for_match(entity.canonical_name).casefold():
        return _text(entity.display)
    return _text(entity.canonical_name)


def _scope(opp: Opportunity) -> str:
    values = (opp.execution_unit, opp.site, opp.title if opp.opportunity_type == "project_research" else None,
              opp.project_ref or opp.lot_ref)
    return " · ".join(_text(value) for value in dict.fromkeys(values) if value) or "执行单元待核"


def _source_link(document: DocumentVersion, locator: str) -> str:
    page = _PAGE.match(locator or "") if document.locator_kind == "page" else None
    url = ""
    try:
        parsed = urlsplit(document.url)
        if parsed.hostname and parsed.username is None and parsed.password is None:
            file_is_pdf = parsed.path.lower().endswith(".pdf") or (parsed.hostname == "arxiv.org" and parsed.path.startswith("/pdf/"))
            url = reader_source_target(document.url, page=int(page[1] or page[2]) if page and file_is_pdf else None)
    except ValueError:
        pass
    source = _text(document.title or document.publisher or "查看原件", 90)
    return f"[{source}](<{url}>)" if url else source


def _format_claim(case: _Evaluation, claim: Claim, *, include_quote: bool = False) -> list[str]:
    document = case.documents[claim.document_id]
    link = _source_link(document, claim.locator)
    evidence_level = "摘要" if document.access_level == AccessLevel.ABSTRACT else document.access_level.value_cn
    support = {Support.SUPPORT: "已核记录", Support.REBUTTAL: "已核反证", Support.BACKGROUND: "背景资料"}[claim.support]
    scoring = _scored_claims(case.scores.get(claim.opportunity_id))
    score_note = f"用于{scoring[claim.claim_id].value_cn}评分" if claim.claim_id in scoring else "该条未计入七维评分"
    facts = [f"- **{support}** {_text(claim.fact, 470)}"]
    if len(case.opportunities) > 1:
        facts[0] += f"（{_scope(case.opportunities[claim.opportunity_id])}）"
    details = (_text(document.publish_date), _text(claim.locator, 110), evidence_level, score_note)
    note = " · ".join(dict.fromkeys(item for item in details if item))
    facts.append(f"  依据 {link}（{note}）")
    if include_quote and claim.quote:
        facts.append(f"  原文摘记「{_text(claim.quote, 144)}」")
    return facts


def _scored_claims(score: OpportunityScore | None) -> dict[str, Dimension]:
    return ({claim_id: value.dimension for value in score.dimensions.values() if value.anchor is not None
             for claim_id in value.claim_ids} if score else {})


def _question_words(question: str) -> set[str]:
    tokens = _TERMS.findall(_QUESTION_FILLER.sub(" ", question))
    words = set()
    for token in tokens:
        if not util.has_cjk(token):
            if len(token) >= 2:
                words.add(token)
            continue
        if len(token) >= 3:
            words.update(token[index:index + 3] for index in range(len(token) - 2))
        if 2 <= len(token) <= 16:
            words.add(token)
    return words


def _rank_text(text: str, topics: Sequence[_Topic], words: set[str]) -> int:
    normalized = util.nfkc(text).casefold()
    matches = {term for topic in topics for term in topic.terms if term in normalized}
    return sum(len(term) for term in matches | {word for word in words if word in normalized})


def _rank_claims(case: _Evaluation, question: str, topics: Sequence[_Topic], *, overview: bool,
                 opportunity_id: str | None = None, limit: int = 5) -> list[Claim]:
    words = _question_words(question)
    identifiers = _IDENTIFIER.findall(question)
    programs = _NAMED_PROGRAM.findall(question)
    years = re.findall(r"(?<!\d)(20\d{2})(?:\s*年|[-/])", question)
    scoring = {key: _scored_claims(score) for key, score in case.scores.items()}
    ranked = []
    for claim in case.claims:
        if opportunity_id and claim.opportunity_id != opportunity_id:
            continue
        document = case.documents[claim.document_id]
        claim_text = " ".join((claim.fact, claim.quote, document.title, document.url))
        normalized = util.nfkc(claim_text).casefold()
        if identifiers and not any(identifier in normalized for identifier in identifiers):
            continue
        if programs and not any(program in normalized for program in programs):
            continue
        if years and not any(year in (normalized + " " + (document.publish_date or "")) for year in years):
            continue
        direct = _rank_text(claim_text, (), words)
        relevance = _rank_text(claim_text, topics, set())
        if not overview and not (relevance or direct):
            continue
        scored = claim.claim_id in scoring.get(claim.opportunity_id, {})
        dimension_match = any(claim.dimension in topic.dimensions for topic in topics)
        ranked.append(((direct, relevance, dimension_match, scored, claim.support != Support.BACKGROUND,
                        claim.confidence.rank, document.access_level.rank), claim))
    ranked.sort(key=lambda row: row[0], reverse=True)
    result = []
    used = set()
    for _, claim in ranked:
        source = case.documents[claim.document_id]
        key = (claim.opportunity_id, claim.evidence_independence_key or source.url or source.document_id, claim.judgment_key)
        if key not in used:
            used.add(key)
            result.append(claim)
        if len(result) >= limit:
            break
    return result


def _relevant_gaps(case: _Evaluation, question: str, topics: Sequence[_Topic], *,
                   overview: bool, opportunity_id: str | None = None, limit: int = 4) -> list[Gap]:
    words = _question_words(question)
    ranked = []
    for gap in case.gaps:
        if opportunity_id and gap.opportunity_id != opportunity_id:
            continue
        relevance = _rank_text(gap.description, topics, words)
        dimension_match = any(gap.dimension in topic.dimensions for topic in topics)
        if relevance or dimension_match or overview:
            ranked.append(((dimension_match, relevance, gap.priority), gap))
    ranked.sort(key=lambda row: row[0], reverse=True)
    return [gap for _, gap in ranked[:limit]]


def _format_gap(case: _Evaluation, gap: Gap, *, show_scope: bool) -> str:
    prefix = f"**{_scope(case.opportunities[gap.opportunity_id])}** " if show_scope else ""
    return f"- {prefix}{_text(gap.description, 220)}"


def _formal_total(score: OpportunityScore | None) -> str:
    if score and score.s is not None:
        return f"{score.s:g}/100"
    if score and score.l is not None and score.u is not None:
        return f"无正式分（{score.l:g}–{score.u:g}）"
    return "未形成正式分"


def _coverage(score: OpportunityScore | None) -> str:
    return f"{score.coverage:.0%}" if score and score.coverage is not None else "未知"


def _tier(score: OpportunityScore | None) -> str:
    return score.tier.value_cn if score and score.tier else "未分档"


def _qualification(score: OpportunityScore | None) -> str:
    status = score.qualification.get("status") if score else None
    return {"pass": "通过", "fail": "未通过", "pending": "待核"}.get(status, "未知")


def _window(opp: Opportunity) -> str:
    result = opp.window_status.value_cn
    if opp.window_deadline:
        result += f"（截止 {_text(opp.window_deadline)}，{_text(opp.window_tz)}）"
    return result


def _ledger_summary(case: _Evaluation, question: str) -> list[str]:
    lines = []
    if _OVERVIEW.search(question):
        score = case.scores.get(case.representative)
        lines.extend([f"代表机会为 {_scope(case.opportunities[case.representative])}。分档为{_tier(score)}，"
                      f"得分为{_formal_total(score)}，证据覆盖率为{_coverage(score)}。", ""])
    if _WINDOW_QUESTION.search(question):
        lines.append("**账本中的采购窗口**")
        lines.extend(f"- {_scope(opp)}为{_window(opp)}。" for opp in case.opportunities.values())
        lines.append("")
    return lines


def answer_followup(run_dir: Path, run_id: str, question: str) -> str:
    """Use the selected object's saved, traceable evidence to answer a question."""
    return _render_evidence_reply(_read_evaluation(run_dir, run_id), question)


def _render_evidence_reply(case: _Evaluation, question: str) -> str:
    normalized = util.nfkc(question).casefold().strip()
    topics = tuple(topic for topic in _TOPICS if any(term in normalized for term in topic.terms))
    overview = bool(_OVERVIEW.search(normalized)) and not topics
    claims = _rank_claims(case, normalized, topics, overview=overview)
    gaps = _relevant_gaps(case, normalized, topics, overview=overview)
    focus = f"核对{'、'.join(topic.label for topic in topics)}。" if topics else ""
    lines = [f"### {_name(case)}｜追问", "", f"读取截至 {_text(case.run.cutoff_date)} 的冻结评估。{focus}", ""]
    if case.run.status == RunStatus.PARTIAL:
        lines.extend(["这次评估部分完成，以下为已冻结的阶段性结果。", ""])
    lines.extend(_ledger_summary(case, normalized))
    if claims:
        lines.append("**与问题相关的账本证据**")
        for claim in claims:
            lines.extend(_format_claim(case, claim, include_quote=True))
    else:
        lines.append("现有冻结材料里未找到能直接回答这项追问的已核原文。")
    if _METHOD_QUESTION.search(normalized) and _ROLE_QUESTION.search(normalized) and not any(
        claim.fact_class != "direction.identity" and _ROLE_EVIDENCE.search(claim.fact + claim.quote)
        and not _ROLE_UNCERTAINTY.search(claim.fact) and claim.support == Support.SUPPORT for claim in claims
    ):
        lines.extend(["", "现有资料仍缺少能确认样品来源、实验地点或人员分工的直接记录。"])
    if _FUNDING_QUESTION.search(normalized) and not any(
        claim.dimension == Dimension.PURCHASING_POWER and claim.support == Support.SUPPORT
        and claim.fact_class not in {"purchase.group_revenue", "purchase.project_fund_general"} for claim in claims
    ):
        lines.extend(["", "选中对象的项目经费口径仍待核实。需要对应立项记录、金额或经费归口等直接依据。"])
    if gaps:
        lines.extend(["", "**仍待核实**"])
        lines.extend(_format_gap(case, gap, show_scope=len(case.opportunities) > 1) for gap in gaps)
    return "\n".join(lines)


def compare_research_runs(runs: Sequence[tuple[Path, str]]) -> str:
    """Align the project's seven metrics without joining the objects' evidence or scores."""
    if len(runs) < 2 or len({run_id for _, run_id in runs}) != len(runs):
        raise InputError("请至少选择两个不同的评估对象。")
    cases = [_read_evaluation(directory, run_id) for directory, run_id in runs]
    reps = [case.opportunities[case.representative] for case in cases]
    scores = [case.scores.get(case.representative) for case in cases]

    def row(label: str, values: Sequence[str]) -> str:
        return "| " + " | ".join([label, *values]) + " |"

    lines = ["### 对象对比", "",
             "每列采用该对象账本中按现有规则选出的代表机会。维度档位为 0–5，缺证保持未知。"]
    if len({case.entity.track for case in cases}) > 1:
        lines.append("学术与产业的权重和资格口径不同。并列展示各自的结果，跨轨不做总分排名。")
    if len({case.run.config_versions.get("rubric") for case in cases}) > 1:
        lines.append("这些评估使用了不同版本的评分细则，直接比档位时需核对口径。")
    lines.extend(["", row("项目", [_name(case) for case in cases]), row("---", ["---"] * len(cases)),
                  row("轨迹", [case.entity.track.value_cn for case in cases]),
                  row("资料截止日", [_text(case.run.cutoff_date) for case in cases]),
                  row("评估完成状态", [case.run.status.value_cn for case in cases]),
                  row("代表机会", [_scope(opp) for opp in reps]),
                  row("分档", [_tier(score) for score in scores]),
                  row("资格", [_qualification(score) for score in scores]),
                  row("正式总分或区间", [_formal_total(score) for score in scores]),
                  row("证据覆盖率（按轨迹权重）", [_coverage(score) for score in scores]),
                  row("采购窗口", [_window(opp) for opp in reps])])
    for dimension in DIMENSIONS:
        values = []
        for score in scores:
            item = score.dimensions.get(dimension.value) if score else None
            values.append(f"{item.anchor}/5" if item and item.anchor is not None else "未知")
        lines.append(row(dimension.value_cn, values))
    for case in cases:
        lines.extend(["", f"#### {_name(case)}的依据与待核项"])
        claims = _rank_claims(case, "", (), overview=True, opportunity_id=case.representative, limit=2)
        for claim in claims:
            lines.extend(_format_claim(case, claim))
        gaps = _relevant_gaps(case, "", (), overview=True, opportunity_id=case.representative, limit=2)
        if gaps:
            lines.append("- **待核** " + "。".join(_text(gap.description, 150).rstrip("。") for gap in gaps) + "。")
        if not claims and not gaps:
            lines.append("- 此代表机会暂无可展示的原件或待核记录。")
    return "\n".join(lines)
