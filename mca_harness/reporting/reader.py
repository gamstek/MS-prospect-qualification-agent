"""Reader-facing reports of the three business judgments in a frozen run."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from html import escape
from urllib.parse import urlsplit

from .. import util
from ..academic_papers import (
    PAPER_NEED_LEAD,
    describe_paper_methods,
    indexed_author_affiliation_matches,
    is_indexed_paper,
    paper_identity,
    paper_manual_review_rows,
    paper_need_quote,
    paper_original_review_rows,
    paper_task_material,
)
from ..decision.pilot import BOTTLENECK_FACTS, MATERIAL_TASK_FACTS, build_pilot_plan
from ..decision.workflow import ORIGINAL_LEVELS, bound_procurement, scope_claims, workflow_enabled
from ..domain import (
    RC,
    AccessLevel,
    ClaimStatus,
    Dimension,
    DocType,
    ObsStatus,
    Support,
    Tier,
    Track,
    WindowStatus,
)
from ..errors import StoreError
from ..evidence.verifier import citation_issue
from ..experiment_review import experiment_review, find_experiment_focus
from ..operation_timeline import STAGE_LABELS
from ..runtime.affiliation_conflict import (
    AFFILIATION_SCOPE,
    academic_affiliation_candidates,
    classify_academic_affiliation,
)
from ..tools.connectors.academic_portal import campus_root
from ..tools.connectors.procurement import labelled_lot_refs
from .information_types import LEVEL_LABELS, InformationProfile, ReviewLead
from .presales import COMPLIANCE_LABELS, PresalesAssessment, build_presales_assessments
from .publish import reader_source_target
from .report import (
    _closed_window_action,
    _fmt_num,
    _is_hard_risk,
    _plain_text,
    _risk_code,
    _risk_text,
    _tiered_scores,
    _window_deadline_text,
)
from .review_queue import ReviewSources, highlights, level_label, review_text, scoring_status

_TOPICS = {
    "association": (Dimension.DIRECTION,),
    "intent": (Dimension.WILLINGNESS,),
    "need": (Dimension.PAIN, Dimension.INTEGRATION, Dimension.AUTOMATION, Dimension.COMPLIANCE),
}
_SOURCE_LABELS = {
    DocType.ANNUAL_REPORT: "公司年报", DocType.PROCUREMENT_NOTICE: "采购公告",
    DocType.PROJECT_RECORD: "项目资料", DocType.FACILITY_NOTICE: "实验室资料",
    DocType.PATENT: "专利原文", DocType.PAPER: "论文原文",
}
_PROFILE_DETAIL = re.compile(r"研究团队|课题组|实验室|研究方向|主营|主要从事|现场|生产基地|质控|中试")
_PROFILE_NOISE = re.compile(r"招聘|学术报告|入选.*学科|获评")
_TEAM_IDENTITY = re.compile(r"研究团队为|领[导衔].{0,25}(?:实验室|课题组)|实验室创建者")
_LAB_CONTEXT = re.compile(r"实验室|分析测试中心|检验检测|质检中心|试验线|中试平台|仪器|设备|自动进样|批次放行|签核")
_PROJECT_CONTEXT = re.compile(r"(?:建设|改造|扩产|技改)项目.{0,30}(?:环境影响|环评)|立项申报")
_FUNDING = re.compile(r"经费|获.{0,18}资助|研发投入|预算|营收|营业收入|投资|采购限价")
_THEORETICAL = re.compile(r"属(?:于)?(?:理论|模拟)|理论(?:工作|研究|建模|机制|预测)|数值模拟|(?:非|无|未见)实测")
_READ_METHOD = re.compile(r"^(?:该)?论文(?:明确)?(?:实测|实验)中使用了([^，；。]+)")
_EXPERIMENT = re.compile(r"实测|实验表征|实际执行实验|作者贡献|实验分工|测量在|实验.{0,5}测量|负责执行实验|样品.{0,5}制备|制备.{0,5}样品")
_CONTRIBUTION = re.compile(r"^作者贡献.{0,10}[：:]")
_RESEARCH_FIELDS = re.compile(r"研究方向|研究领域|研究侧重|理论模拟|理论研究|理论建模|理论机制|计算|拓扑|磁性|模型|模拟")
_MEASUREMENT = re.compile(r"低温测量|红外测量|拉曼测量|XRD\s*测量|衍射测量|输运测量|力学测试|测厚|质检测量")
_INTERNAL_KEY = re.compile(r"\b(?:(?:QT|ED|OBS|O-ACA|O-IND|C-O-ACA|C-O-IND)-[A-Za-z0-9-]+|[a-f0-9]{64})\b")
_PAGE = re.compile(
    r"^(?:(?:PDF\s*)?(?:第\s*)?(\d+)\s*页|(?:p(?:age)?\.?\s*)(\d+)(?!\d))", re.IGNORECASE
)
_UNSET = {None, "", "—", "待核", "待定位", "unknown", "pending"}
_PROCUREMENT_FACT = "willingness.procurement_event"
_FUNDING_FACTS = {
    "purchase.project_fund_general", "purchase.unit_project_fund", "purchase.amount_or_owner",
    "purchase.special_purpose_amount_owner_window",
}
_CARD_COVERAGE_LABELS = {
    "verified": "有支持证据", "no_support": "已查，未获支持证据", "unavailable": "来源受限",
    "pending": "待核验", "not_applicable": "当前机会不适用",
}
_FIRST_PROBE_LABELS = {
    "pending": "待首查", "prerequisite": "缺首查前置条件", "no_source": "待首查 · 无可用入口",
    "fixture": "离线模拟核验",
}


def _text(value):
    value = escape(_INTERNAL_KEY.sub("", _plain_text(value, limit=None)), quote=False)
    return re.sub(r"[\\`*_{}\[\]|]", lambda match: "\\" + match[0], value)


def _fact_text(fact, *, brief=False):
    text = re.sub(r"^(?:公司主体身份|事实描述)[：:]\s*", "", fact.fact.strip())
    text = re.sub(r'"([^"\n]+)"', r"“\1”", text)
    business = re.search(r"(?:；|;)\s*(主营[^。；]+)", text)
    if business:
        text = "公司" + business[1]
    approval = re.match(r"([^，。；]+?项目)的?环境影响报告[表书].*?获[^，。；]*批复", text)
    if approval:
        site = re.search(r"(?:建设|项目)地点(?:为|在)([^，。；]+)", text)
        year = re.search(r"(20\d{2})(?:年|-\d{2}-\d{2})\s*批复", text)
        date = f"于 {year[1]} 年" if year and not brief else "已"
        text = f"{approval[1]}{date}获环评批复" + (f"，建设地点为{site[1]}" if site else "")
    grant = re.match(r"(.+?获[^，；。]{2,32}资助)[，；。](?=实现|原文未)", text)
    if grant:
        text = grant[1]
    if brief:
        team = re.match(r"(.+?(?:研究团队为|团队为|组建了|牵头建设|创建并领导)[^，；。]+)(?=[，；。]|$)", text)
        call = re.match(r"(.+?)发布通知，组织开展(.+?立项申报)[，。]", text)
        method = _READ_METHOD.match(text)
        if team:
            text = team[1]
        elif call:
            text = f"{call[1]}公布{call[2]}安排"
        elif method:
            text = f"相关论文记载使用了{method[1]}开展实验"
    return _text(text.rstrip("。 ").replace("；", "。")) + "。"


def _contribution_text(fact, researcher):
    """Keep the named scholar's own assignment distinct from the other authors'."""
    if not researcher or not _CONTRIBUTION.match(fact.fact):
        return ""
    parts = re.split(r"[；;]", _CONTRIBUTION.sub("", fact.fact))
    own = next((part.strip() for part in parts if researcher in part), "")
    if not own:
        return ""
    own = re.sub(r"^[A-Za-z. -]+[（(][^）)]*" + re.escape(researcher) + r"[^）)]*[）)]", researcher, own)
    own = own.replace("获取经费及设备材料技术资源并指导管理研究团队", "负责经费获取、设备及技术资源协调，并指导研究团队")
    other = " ".join(part for part in parts if researcher not in part)
    roles = [role for role, pattern in (("执行实验", r"执行实验|实际开展实验"),
                                        ("红外测量", r"红外测量"), ("设备支持", r"提供设备"))
             if re.search(pattern, other)]
    prefix = f"根据作者贡献声明，{'、'.join(roles)}由其他合作者承担。" if roles else ""
    return prefix + _text(own.rstrip("。 ")) + "。"


def _link(url, label, *, page=None):
    target = reader_source_target(url, page=page)
    return f"[{_text(label)}](<{target}>)" if target else ""


def _document_link(document, label, locator=""):
    if document is None:
        return ""
    page = None
    if document.locator_kind == "page" and (match := _PAGE.match(locator or "")):
        number = int(match[1] or match[2])
        ranges = (document.identifiers or {}).get("pdf_page_ranges", ())
        if number > 0 and (not ranges or number <= len(ranges)):
            try:
                url = urlsplit(document.url)
            except ValueError:
                return ""
            if url.path.lower().endswith(".pdf") or (url.hostname == "arxiv.org" and url.path.startswith("/pdf/")):
                page = number
    return _link(document.url, label, page=page)


def _claim_link(document, claim):
    if document is None:
        return ""
    label = _SOURCE_LABELS.get(document.doc_type, "查看原文")
    title = document.title or ""
    if document.access_level == AccessLevel.ABSTRACT:
        label = "论文摘要" if document.doc_type == DocType.PAPER else "资料摘要"
    elif "环境影响" in title or "环评" in title:
        label = "项目环评原文"
    elif "申报" in title and "实验室" in title:
        label = "实验室项目申报通知"
    elif label == "查看原文" and _TEAM_IDENTITY.search(claim.fact):
        label = "团队介绍"
    elif label == "查看原文" and 2 <= len(title) <= 22 and re.search(r"[\u3400-\u9fff]", title):
        label = title
    return _document_link(document, label, claim.locator)


def _named_document_link(document, locator=""):
    title = util.clip(document.title or document.publisher or "查看原文", 84)
    if document.access_level == AccessLevel.ABSTRACT:
        title += "（摘要）"
    if document.publish_date and document.publish_date not in title:
        title += f"｜{document.publish_date}"
    return _document_link(document, title, locator)


class _ReaderReport:
    def __init__(self, run, config, views, track, traceable, read_document, *,
                 read_affiliation_document=None):
        from .card_activity import report_card_activity

        self.run = run
        self.config = config
        self.track = track
        self.tracks = (track,) if track else tuple(Track(value) for value in run.tracks)
        self.entities = {entity.entity_id: entity for entity in views["entities"]}
        self.opportunities = {opp.opportunity_id: opp for opp in views["opportunities"]
                              if track is None or opp.track == track}
        self.scores = {key: score for key, score in views["scores"].items() if key in self.opportunities}
        self.order = [score.opportunity_id for score in _tiered_scores(self.scores)]
        self.order.extend(sorted(self.opportunities.keys() - self.scores.keys()))
        self.documents = views["documents"]
        self.traceable = traceable
        self._assessment_views = views
        self._presales: Mapping[str, PresalesAssessment] | None = None
        self.read_document = read_document
        self.read_affiliation_document = read_affiliation_document or read_document
        self.paper_methods = {}
        self.original_texts = {}
        self.facts = defaultdict(list)
        self.claims = {}
        self.observations = views["observations"]
        profiles = views.get("information_profiles", {})
        self.information_profiles: Mapping[str, InformationProfile] = (
            profiles if isinstance(profiles, Mapping) else {}
        )
        self.review_sources = (
            ReviewSources(self.documents.values(), self.observations)
            if self.information_profiles else None
        )
        observations_by_opportunity = defaultdict(list)
        for observation in self.observations:
            observations_by_opportunity[observation.opportunity_id].append(observation)
        for claim in views["claims"]:
            if claim.opportunity_id in self.opportunities:
                self.claims[claim.claim_id] = claim
                if claim.status == ClaimStatus.ACCEPTED:
                    opportunity = self.opportunities[claim.opportunity_id]
                    if (opportunity.track == Track.ACADEMIC and claim.judgment_key == "DIR-IDENTITY"
                            and (doc := self.documents.get(claim.document_id)) and is_indexed_paper(doc)
                            and not indexed_author_affiliation_matches(
                                doc, claim.citations, self.entities.get(opportunity.entity_id), opportunity,
                                observations_by_opportunity[claim.opportunity_id], config)):
                        continue
                    self.facts[claim.opportunity_id].append(claim)
        self.conflicts = [item for item in views["conflicts"]
                          if item.opportunity_id in self.opportunities and item.status == "open"]
        self.receipt = views["receipt"]
        self.tasks = views.get("tasks", ())
        self.research_comparisons = defaultdict(list)
        self.review_need_leads = defaultdict(list)
        recorded = {}
        for event in views.get("events", ()):
            payload = event.get("payload") or {}
            if not isinstance(payload, Mapping):
                continue
            if event.get("event_type") == "evidence_decision" and isinstance(payload.get("comparison"), Mapping):
                self.research_comparisons[event.get("opportunity_id")].append(payload["comparison"])
            if event.get("event_type") == "evidence_review":
                read_ids = set(payload.get("document_ids", ()))
                self.review_need_leads[event.get("opportunity_id")].extend(
                    lead for lead in payload.get("need_leads", ())
                    if isinstance(lead, Mapping) and lead.get("document_id") in read_ids
                )
            if (event.get("event_type") == "q_card_coverage"
                    and event.get("run_id", run.run_id) == run.run_id
                    and event.get("opportunity_id") in self.opportunities):
                recorded[event["opportunity_id"]] = payload
        self.card_activity = report_card_activity(
            run, config, views, self.opportunities, self.entities, traceable, recorded,
        )
        self.q_card_coverage = {
            key: activity.receipt for key, activity in self.card_activity.items()
        }
        self.historical_card_coverage = {
            key: value for key, value in recorded.items()
            if key not in self.card_activity or not self.card_activity[key].auditable
        }

    def _semantic_disclosure(self, key: str, *, detailed: bool) -> list[str]:
        """Show scoped machine interpretations and their original sources for human review."""
        from ..runtime.semantic_claims import AXIS_CHECKS

        score = self.scores.get(key)
        rows = []
        for claim in self.claims.values():
            if claim.opportunity_id != key or claim.run_id != self.run.run_id:
                continue
            reasons = set(claim.reasons)
            if not reasons.intersection({
                "AXIS_SEMANTIC_REVIEWED", "AXIS_SEMANTIC_PENDING", "AXIS_SEMANTIC_CONFLICT",
                "WORKFLOW_EQUIVALENCE_SUPPORTED", "WORKFLOW_EQUIVALENCE_REVIEWABLE",
            }):
                continue
            dimension = claim.dimension
            item = score.dimensions.get(dimension.value) if score else None
            source = self.documents.get(claim.document_id)
            if source is None or source.run_id != self.run.run_id:
                continue
            cited = item and item.anchor is not None and claim.claim_id in item.claim_ids
            if claim.status != ClaimStatus.ACCEPTED:
                status = "待人工判断，未计分"
            elif self.traceable is not None and claim.claim_id not in self.traceable:
                status = "出处待复查"
            elif cited:
                status = f"评分已引用，维度 {item.anchor} 档"
            else:
                status = "评分未引用"
            link = _claim_link(source, claim) or "原件链接待核"
            line = f"- **{dimension.value_cn} · {status}** {link}"
            if detailed:
                fact = review_text(claim.fact, 160) or "请查阅原件"
                quote = review_text(claim.quote, 240) or "请查阅原件"
                location = review_text(claim.locator, 60)
                if location:
                    line += f" · {_text(location)}"
                label = "系统解读" if claim.status == ClaimStatus.ACCEPTED else "待核解读"
                caution = "原文含否定或中止条件。" if "AXIS_SEMANTIC_CONFLICT" in reasons else ""
                line += (
                    f"\n  - 原文摘录「{_text(quote)}」"
                    f"\n  - {label}「{_text(fact)}」"
                    f"\n  - 复核要点　{caution}{AXIS_CHECKS[dimension]}。"
                )
            rows.append(line)
        if not rows:
            return []
        return [
            "**七维语义判断 · 请人工复核**", "",
            "以下资料含系统对原文的语义判断。请结合原件及上下文决定采纳、退回或补证。"
            "机器评分仅供售前筛选，待核项不作零分或反证。", "",
            *dict.fromkeys(rows), "",
        ]

    def q_card_coverage_lines(self, key: str, *, detailed: bool = False) -> list[str]:
        """Append review material only at the shared post-draft publication step."""
        lines = self.presales_lines(key, detailed=detailed)
        lines.extend(self._card_progress_lines(key, detailed=detailed))
        lines.extend(self._semantic_disclosure(key, detailed=detailed))
        profile = self.information_profiles.get(key)
        if (
            not isinstance(profile, InformationProfile)
            or profile.opportunity_id != key
            or not self.review_sources
        ):
            return lines
        maturity = _text(review_text(profile.maturity, 80) or "待核")
        levels = "、".join(
            f"{dim.value_cn} {level_label(profile.levels.get(dim, 0), short=True)}"
            for dim in Dimension
        )
        lines.extend([
            (
                f"**信息覆盖** {profile.covered}/{len(Dimension)} 维，"
                f"加权 {profile.coverage_percent}%。**冻结业务成熟度** {maturity}"
            ),
            "",
            f"**信息证据等级（L0–L5）** {levels}。",
            "",
        ])
        if detailed:
            legend = "、".join(level_label(i) for i in range(len(LEVEL_LABELS)))
            lines.extend([f"{legend}。信息等级仅供复核，不改变业务评分与准入。", ""])
        score = self.scores.get(key)
        for lead in profile.leads:
            if lead.level == 0 and scoring_status(lead, score) == "冻结评分已引用":
                lines.extend([
                    (
                        f"**冻结引用需复查 · {lead.dimension.value_cn}** "
                        f"{_text(review_text(lead.reason, 90))} 图中仍显示原批次的档位。"
                    ),
                    "",
                ])
        chosen = highlights(profile, score, self.review_sources)
        for separate, title in ((False, "人工复核"), (True, "独立范围（不计入本机会）")):
            group = [lead for lead in chosen if lead.separate == separate]
            if group:
                lines.extend([f"**{title}**", ""])
                for lead in group if detailed else group[:1]:
                    lines.append(self._review_line(key, lead, detailed=detailed))
                lines.append("")
        if detailed and chosen:
            lines.extend(["全部线索及来源见导出表「人工复核」。", ""])
        return lines

    @property
    def presales(self) -> Mapping[str, PresalesAssessment]:
        """Read the projection lazily, independently of model brief construction."""
        if self._presales is None:
            supplied = self._assessment_views.get("presales_assessments")
            if isinstance(supplied, Mapping):
                self._presales = supplied
            elif self.information_profiles and self.traceable is not None:
                self._presales = build_presales_assessments(
                    self.run, self.config, self._assessment_views, traceable=self.traceable or (),
                )
            else:
                self._presales = {}
        return self._presales

    def presales_queue_lines(self, *, limit: int | None = None) -> list[str]:
        """Render the ordered research actions separately from formal score ranks."""
        lines = []
        for track in self.tracks:
            entries = sorted(
                (
                    a for key, a in self.presales.items()
                    if key in self.opportunities and a.track == track
                    and a.research_order is not None
                ),
                key=lambda a: a.research_order,
            )
            if entries:
                lines.extend([f"**{track.value_cn}研究行动队列**", ""])
                lines.extend(
                    f"- 第 {a.research_order} 位 · {self.label(a.opportunity_id)} · "
                    f"{a.action_label}。{a.next_question}"
                    for a in entries[:limit]
                )
                lines.append("")
        return lines

    def presales_lines(self, key: str, *, detailed: bool = False) -> list[str]:
        """Render one assessment for the brief and both detailed report paths."""
        row = self.presales.get(key)
        if row is None:
            return []
        action = (
            f"**售前行动 · {row.action_label}** {row.reason} **下一步** {row.next_question}"
        )
        if row.next_original:
            action += f" **下份原件** {row.next_original}"
        if row.deadline:
            deadline = _text(review_text(row.deadline, 60))
            timezone = _text(review_text(row.deadline_tz, 60))
            action += f" **记录截止** {deadline}（{timezone}）"
        checked = (
            f"**已核分数** {_fmt_num(row.verified_total)}/100"
            if row.verified_total is not None
            else f"**已核区间** {_fmt_num(row.lower)}–{_fmt_num(row.upper)}/100"
        )
        qualification = (
            "已核执行主体" if row.scope_verified else "对象级研究线索，执行主体待核"
        )
        strength = (
            f"可评部分 {row.match_strength:.1f}/100"
            if row.match_strength is not None else "暂不出分，需方向有档且至少两维有档"
        )
        coverage = (
            f"覆盖 {row.available_weight}%，其中 {row.verified_weight}% 已核，"
            f"另 {row.available_weight - row.verified_weight}% 为待核预估"
        )
        interval_note = (
            "。区间由缺项在 0–5 档内取值得到" if row.verified_total is None else ""
        )
        lines = [
            action, "",
            f"{checked}{interval_note}。**合规** {COMPLIANCE_LABELS[row.compliance]}。"
            f"**窗口** {row.window.value_cn}。", "",
            f"**研究初评** {strength}，{coverage}。{qualification}。", "",
        ]
        if detailed and row.representative and len(self.order) > 1:
            lines.extend(["**代表机会** 本对象的代表记录。", ""])
        if row.research_order is not None:
            lines.extend([f"**本轨研究次序** 第 {row.research_order} 位。", ""])
        if row.review_upgrades:
            dims = "、".join(dim.value_cn for dim in row.review_upgrades)
            lines.extend([f"**高于已核值的待核线索** {dims}，沿用已核档位。", ""])
        if row.axes and (detailed or row.match_strength is None):
            sources = self.review_sources or ReviewSources(
                self.documents.values(), self.observations,
            )
            for axis in row.axes:
                status = {
                    "estimated": "待核预估",
                    "verified": "已核反证" if axis.anchor == 0 else "已核",
                }[axis.status]
                urls = [sources.document_target(doc_id) for doc_id in axis.document_ids]
                links = [
                    f"[来源 {idx}](<{url}>)" for idx, url in enumerate(
                        dict.fromkeys(url for url in (*urls, axis.source_url) if url), 1
                    )
                ] if detailed else []
                line = f"- {axis.dimension.value_cn} {axis.anchor} 档（{status}）"
                if axis.locator and detailed:
                    line += f" · {_text(review_text(axis.locator, 60))}"
                lines.append(" · ".join([line, *links]))
            lines.append("")
        return lines

    def _review_line(self, key: str, lead: ReviewLead, *, detailed: bool) -> str:
        """Quote one passage, keeping its attribution and verification needs together."""
        kind = review_text(lead.source_kind, 28) or "来源待核"
        location = review_text(lead.locator, 60 if detailed else 24)
        target = self.review_sources.target(key, lead) if self.review_sources else ""
        source = _text(kind)
        if target:
            if lead.document_id:
                source = _document_link(self.documents[lead.document_id], kind, location)
            else:
                source = f"[{source}](<{target}>)"
        excerpt = review_text(lead.excerpt, 140 if detailed else 46)
        reason = review_text(lead.reason, 85 if detailed else 32)
        action = review_text(lead.next_step, 85 if detailed else 32)
        status = scoring_status(lead, self.scores.get(key))
        estimate = self.information_profiles[key].estimate_for(lead)
        proposal = (
            f" **预估 {estimate.anchor} 档（待复核）** {_text(review_text(estimate.basis, 90))}。"
            if estimate else ""
        )
        return (
            f"- **{lead.dimension.value_cn} · {status}** {level_label(lead.level)} · "
            f"{source} · {_text(location or '位置待核')}。"
            f"「{_text(excerpt or '摘录待核')}」{proposal}"
            f" **待核原因** {_text(reason or '需核对适用范围')} "
            f"**下一步** {_text(action or '回查对应原件')}"
        )

    def _card_progress_lines(self, key: str, *, detailed: bool) -> list[str]:
        """Show the same first-probe audit as the radar, identifying legacy-only data."""
        activity = self.card_activity.get(key)
        historical = self.historical_card_coverage.get(key)
        coverage = historical or self.q_card_coverage.get(key) or {}
        cards = coverage.get("cards") or ()
        if not isinstance(cards, (list, tuple)):
            return []
        rows = [row for row in cards if isinstance(row, Mapping)
                and isinstance(row.get("card_id"), str) and re.fullmatch(r"Q\d+", row["card_id"])]
        if not rows:
            return []
        attempted = coverage.get("attempted")
        if type(attempted) is not int or not 0 <= attempted <= len(rows):
            attempted = sum(type(row.get("requests")) is int and row["requests"] > 0
                            for row in rows)
        rebuttals = activity.rebuttals if activity is not None else frozenset()
        verified = sum(row.get("status") == "verified" and row.get("support_dimensions") != []
                       for row in rows)
        first_probe_counts = {state: sum(row.get("first_probe_status") == state for row in rows)
                              for state in _FIRST_PROBE_LABELS}
        proof = (f"有支持证据 {verified} 张" if any("first_probe_status" in row for row in rows)
                 else f"其中 {verified} 张取得支持证据")
        totals = [f"登记 {len(rows)} 张"]
        if historical or (activity and activity.auditable):
            totals.append(f"已实查 {attempted} 张")
        totals.append(proof)
        if rebuttals:
            totals.append(f"有已核反证 {len(rebuttals)} 张")
        totals.extend(f"{label} {first_probe_counts[state]} 张"
                      for state, label in _FIRST_PROBE_LABELS.items() if first_probe_counts[state])
        source = "按本机会外部传输启动回执统计。"
        if historical:
            source = "历史 Q 卡回执记载（缺少可关联的任务或传输审计，原统计未复核）"
            if activity:
                sent, total = activity.receipt["attempted"], activity.receipt["total"]
                source = f"按传输回执可核实 {sent} / {total} 张。" + source
        elif activity and not activity.auditable:
            source = "缺少首查回执，实查数量待核。"
        lines = ["**Q 卡核验进度** " + source + "，".join(totals) + "。", ""]
        if detailed:
            lines.extend(["| Q 卡 | 核验事项 | 状态 | 说明 |", "| --- | --- | --- | --- |"])
            for row in rows:
                title = _text(util.public_event_text(row.get("task"), 120) or "核验事项待补充")
                status = _CARD_COVERAGE_LABELS.get(str(row.get("status") or ""), "状态待核")
                reasons = [row.get("reason")]
                positive = row.get("status") == "verified" and row.get("support_dimensions") != []
                if row.get("status") == "verified" and not positive:
                    status, reasons = "未列正向支持", ["旧回执未列出正向支持维度。"]
                if row["card_id"] in rebuttals:
                    status = f"{status} / 有已核反证" if positive else "有已核反证"
                    reasons = (reasons if positive else []) + ["本卡原件中有已核反证。"]
                first_probe = _FIRST_PROBE_LABELS.get(str(row.get("first_probe_status") or ""))
                if not historical and row.get("first_probe_status") == "sent":
                    status = "已实查 / " + status.removeprefix("已查，")
                    reasons.insert(0, row.get("first_probe_reason"))
                elif first_probe:
                    if positive or row["card_id"] in rebuttals:
                        status = f"{status} / {first_probe}"
                        reasons.append(row.get("first_probe_reason"))
                    else:
                        status = first_probe
                        if row.get("first_probe_reason"):
                            reasons = [row["first_probe_reason"]]
                explanation = " ".join(util.public_event_text(item, 180) for item in reasons)
                reason = _text(explanation or "—")
                lines.append(f"| {row['card_id']} | {title} | {status} | {reason} |")
            lines.append("")
        return lines

    def evidence_question(self, key):
        for row in reversed(self.research_comparisons[key]):
            ids = row.get("claim_ids") or ()
            hypotheses = row.get("hypotheses") or ()
            if (len(hypotheses) != 2 or not all(row.get(field) for field in ("discriminator", "if_present", "if_conflicting"))
                    or not ids or not all(
                    (claim := self.claims.get(ref)) and claim.opportunity_id == key
                    and claim.status == ClaimStatus.ACCEPTED and (self.traceable is None or ref in self.traceable)
                    for ref in ids)):
                continue
            sources = list(dict.fromkeys(_claim_link(self.documents.get(self.claims[ref].document_id), self.claims[ref])
                                         for ref in ids))
            if not sources or not all(sources):
                continue
            a, b = (_text(value).rstrip("。") for value in hypotheses)
            return (f"- **本轮对照验证** 两种待验证的解释分别是{a}，以及{b}。"
                    f"判别依据为{_text(row['discriminator']).rstrip('。')}。"
                    f"若原件支持，{_text(row['if_present']).rstrip('。')}。"
                    f"若存在直接冲突，{_text(row['if_conflicting']).rstrip('。')}。"
                    f"入口查空时保留待核。 {' · '.join(sources)}")
        return ""

    def label(self, key):
        opp = self.opportunities[key]
        entity = self.entities.get(opp.entity_id)
        pieces = (entity.canonical_name if entity else "", opp.execution_unit, opp.site,
                  opp.title if opp.opportunity_type == "project_research" else "", opp.project_ref)
        return " · ".join(_text(part) for part in dict.fromkeys(pieces) if part not in _UNSET) or "对象名称待核"

    def heading(self, key):
        return [f"### {self.label(key)}", ""] if len(self.order) > 1 else []

    def workflow(self, key):
        score = self.scores.get(key)
        return score.business_workflow if score else None

    def exclusion(self, key):
        if closed := _closed_window_action(self.opportunities[key]):
            return closed
        score = self.scores.get(key)
        if not score:
            return ""
        if score.qualification.get("status") == "fail":
            return "本对象未达到客户筛选条件，暂停跟进。"
        for risk in score.risk:
            description = _risk_text(risk, self.config)
            if _is_hard_risk(_risk_code(risk), description, self.config):
                return f"{_text(description).rstrip('。')}。暂停跟进。"
        workflow = score.business_workflow
        if workflow and workflow.stopped:
            step = workflow.association if workflow.association.status == "stopped" else workflow.intent
            return f"{_text(step.reason).rstrip('。')}。"
        return "本对象列为不建议跟进。" if score.tier == Tier.EXCLUDED else ""

    def evidence_candidates(self, key, topic):
        workflow = self.workflow(key)
        step = getattr(workflow, topic) if workflow else None
        preferred = set(step.claim_ids) if step else set()
        candidates = [claim for claim in self.facts[key]
                      if claim.fact.strip() and (claim.dimension in _TOPICS[topic] or claim.claim_id in preferred)]
        if topic == "intent":
            candidates = [claim for claim in candidates if (claim.claim_id in preferred
                          or claim.judgment_key.startswith("WIL-PROC-")
                          or _LAB_CONTEXT.search(claim.fact) or _PROJECT_CONTEXT.search(claim.fact))]
        elif topic == "association":
            candidates = [claim for claim in candidates if (claim.claim_id in preferred
                          or claim.fact_class != "direction.mention" or not _PROFILE_NOISE.search(claim.fact))]

        def rank(claim):
            doc = self.documents.get(claim.document_id)
            date = getattr(doc, "publish_date", None) or ""
            kind = getattr(doc, "doc_type", None)
            access = getattr(doc, "access_level", AccessLevel.METADATA)
            bound = claim.claim_id in preferred
            priority = 0
            if topic == "association":
                priority = (
                    6 if claim.fact_class in MATERIAL_TASK_FACTS else
                    5 if kind == DocType.PAPER and _READ_METHOD.search(claim.fact) else
                    4 if kind != DocType.PAPER and _TEAM_IDENTITY.search(claim.fact) else
                    3 if (kind != DocType.PAPER and _PROFILE_DETAIL.search(claim.fact)
                          and not _PROFILE_NOISE.search(claim.fact)) else
                    2 if claim.fact_class == "direction.partial" and not _THEORETICAL.search(claim.fact) else
                    1 if claim.fact_class == "direction.identity" and not _PROFILE_NOISE.search(claim.fact) else 0
                )
            elif topic == "need":
                priority = int(claim.dimension == Dimension.PAIN)
            direct = bound and (topic != "association" or step.status != "pending" or priority >= 2)
            return (self.traceable is None or claim.claim_id in self.traceable, direct,
                    claim.support != Support.BACKGROUND, priority, date if topic == "intent" else "",
                    claim.validated_anchor or 0, access.rank, date, claim.claim_id)

        return sorted(candidates, key=rank, reverse=True)

    def evidence(self, key, topic):
        selected = []
        seen = set()
        for claim in self.evidence_candidates(key, topic):
            document = self.documents.get(claim.document_id)
            source = getattr(document, "url", None) or claim.document_id
            group = (source, claim.dimension) if topic == "need" else source
            if group not in seen:
                selected.append(claim)
                seen.add(group)
            if len(selected) == (1 if topic == "intent" else 2):
                break
        return selected

    def distinct_findings(self, claims, *, limit):
        """Choose distinct original sources without repeating mirrors of one paper."""
        seen = set()
        selected = []
        for claim in claims:
            doc = self.documents.get(claim.document_id)
            source = (paper_identity(doc) if doc and doc.doc_type == DocType.PAPER else
                      getattr(doc, "url", None)) or claim.document_id
            if source in seen:
                continue
            selected.append(claim)
            seen.add(source)
            if len(selected) == limit:
                break
        return selected

    def finding(self, claim, *, lead=False):
        document = self.documents.get(claim.document_id)
        link = _claim_link(document, claim)
        label = ""
        if self.traceable is not None and claim.claim_id not in self.traceable:
            label = "**原文待复核** "
        elif claim.support == Support.REBUTTAL:
            label = "**相反证据** "
        elif claim.fact_class == "direction.partial" and getattr(document, "doc_type", None) == DocType.PAPER:
            label = "**论文记录** "
        elif lead and claim.support == Support.BACKGROUND:
            label = "**项目背景** "
        return f"{label}{_fact_text(claim, brief=lead)}" + (f" {link}" if link else "")

    def funding(self, key, *, brief=False):
        candidates = [claim for claim in self.facts[key]
                      if claim.dimension == Dimension.PURCHASING_POWER and _FUNDING.search(claim.fact)]
        if not candidates:
            return ""
        score = self.scores.get(key)
        revenue = score.qualification.get("revenue") if score else None
        if isinstance(revenue, dict):
            basis = next((claim for claim in candidates if claim.claim_id == revenue.get("basis")), None)
            if basis and (self.traceable is None or basis.claim_id in self.traceable):
                scope = {"group": "合并", "entity": "母公司单体"}.get(revenue.get("scope"))
                amount = revenue.get("cny_100m")
                year = revenue.get("fiscal_year")
                if scope and isinstance(amount, (int, float)) and year:
                    link = _claim_link(self.documents.get(basis.document_id), basis)
                    return f"{_text(year)} 年{scope}营业收入约 {_fmt_num(amount)} 亿元。" + (f" {link}" if link else "")
        return self.finding(candidates[0], lead=brief)

    def original(self, document_id):
        if document_id not in self.original_texts:
            try:
                self.original_texts[document_id] = self.read_document(document_id) if self.read_document else ""
            except StoreError:
                self.original_texts[document_id] = ""
        return self.original_texts[document_id]

    def paper_need_paragraphs(self, key):
        if self.opportunities[key].track is not Track.ACADEMIC:
            return []
        paragraphs = []
        seen = set()
        leads = list(reversed(self.review_need_leads.get(key, ())))
        leads.extend(lead for obs in reversed(self.observations) if obs.opportunity_id == key
                     for lead in (obs.article_reading or {}).get("leads", ())
                     if lead.get("document_id") in obs.document_ids)
        for lead in leads:
            doc_id = lead.get("document_id")
            if (lead.get("kind") != PAPER_NEED_LEAD or not (doc := self.documents.get(doc_id))
                    or (doc.publish_date and doc.publish_date > self.run.cutoff_date)):
                continue
            value, quote = lead.get("value") or "", lead.get("quote") or ""
            if not paper_need_quote(doc, self.original(doc_id), quote, value):
                continue
            fingerprint = (paper_identity(doc), util.norm_for_match(value).casefold())
            if fingerprint in seen:
                continue
            source_type = "摘要" if doc.access_level == AccessLevel.ABSTRACT else "论文原文"
            source = _named_document_link(doc, source_type)
            signal, next_check = _text(lead.get("signal")), _text(lead.get("verify_next"))
            if source and signal and next_check:
                seen.add(fingerprint)
                card = self.config.cards.get(lead.get("q_card"))
                item = f"**{card.task}** " if card else ""
                paragraphs.append(
                    f"- {item}{signal.rstrip('。')}。可向目标团队核实{next_check.rstrip('。')}。 {source}"
                )
            if len(paragraphs) >= 2:
                break
        return paragraphs

    def detail_claims(self, key, *dimensions):
        score = self.scores.get(key)
        preferred = {ref for dimension in dimensions if score and (row := score.dimensions.get(dimension.value))
                     for ref in row.claim_ids}
        candidates = [claim for claim in self.facts[key] if claim.dimension in dimensions and claim.fact.strip()
                      and (self.traceable is None or claim.claim_id in self.traceable)
                      and (doc := self.documents.get(claim.document_id)) and reader_source_target(doc.url)
                      and (not doc.publish_date or doc.publish_date <= self.run.cutoff_date)]
        return sorted(candidates, key=lambda claim: (claim.claim_id in preferred, claim.support != Support.BACKGROUND,
                      claim.validated_anchor or 0, self.documents[claim.document_id].publish_date or ""), reverse=True)

    def contextual_claims(self, key, *dimensions, project_history=False):
        """Use locatable passages for background without promoting an unaccepted claim."""
        reasons = {RC.R_DATE_MISSING, RC.R_DATE_OUT_OF_WINDOW, RC.R_REVIEW_REQUIRED}
        allowed = {DocType.FACILITY_NOTICE, DocType.ANNUAL_REPORT, DocType.PROJECT_RECORD, DocType.PROCUREMENT_NOTICE}
        minimum = int(self.config.thresholds.get("report.min_quote_chars", 8))
        for claim in self.claims.values():
            if (claim.opportunity_id != key or claim.status not in {ClaimStatus.GAP, ClaimStatus.REJECTED}
                    or claim.reason_code not in reasons or not claim.fact.strip()):
                continue
            doc = self.documents.get(claim.document_id)
            if (not doc or not reader_source_target(doc.url) or (doc.publish_date and doc.publish_date > self.run.cutoff_date)):
                continue
            historical = project_history and (doc.doc_type == DocType.PROJECT_RECORD or re.search(r"项目列表|重大项目", doc.title))
            if not historical and (claim.dimension not in dimensions or doc.doc_type not in allowed):
                continue
            if (text := self.original(doc.document_id)) and not citation_issue(doc, text, claim.citations, minimum)[1]:
                yield claim

    def detail_evidence(self, claims, *, sources=2, per_source=2):
        """Group distinct findings by original and retain page links for different rows."""
        groups = {}
        seen = set()
        for claim in claims:
            doc = self.documents[claim.document_id]
            source = (paper_identity(doc) if doc.doc_type == DocType.PAPER else doc.url) or doc.document_id
            fact = _fact_text(claim)
            if fact in seen or (source not in groups and len(groups) >= sources):
                continue
            group = groups.setdefault(source, [])
            if len(group) >= per_source:
                continue
            if link := _named_document_link(doc, claim.locator):
                group.append((fact, link))
                seen.add(fact)
        return [f"{' '.join(fact for fact, _ in group)} {' · '.join(dict.fromkeys(link for _, link in group))}"
                for group in groups.values() if group]

    def evidence_block(self, label, claims, *, sources=2, per_source=2):
        lines = []
        for index, text in enumerate(self.detail_evidence(claims, sources=sources, per_source=per_source)):
            lines.extend([f"**{label}** {text}" if index == 0 else text, ""])
        return lines

    def funding_citations(self, key):
        from ..runtime.academic_seeds import paper_funding_seeds

        observed = {obs.task_id for obs in self.observations if obs.opportunity_id == key}
        linked = {}
        extracted = {}
        for task in self.tasks:
            proof = task.params.get("evidence_followup") or {}
            if (task.task_id not in observed or proof.get("kind") != "project_number"
                    or not proof.get("funding_acknowledgment")):
                continue
            doc = self.documents.get(proof.get("origin_document_id"))
            ref = str(proof.get("identifier") or "")
            if (not doc or not re.fullmatch(r"[A-Za-z0-9][-A-Za-z0-9/_.]{3,39}", ref)
                    or doc.doc_type != DocType.PAPER or doc.access_level not in ORIGINAL_LEVELS
                    or not doc.publish_date or doc.publish_date > self.run.cutoff_date):
                continue
            text = self.original(doc.document_id)
            if doc.document_id not in extracted:
                extracted[doc.document_id] = {seed.identifier: seed for seed in paper_funding_seeds(doc, text)}
            seed = extracted[doc.document_id].get(ref)
            if not seed or seed.quote not in proof.get("quotes", ()) or not util.find_quote(seed.quote, text).found:
                continue
            if link := _named_document_link(doc, seed.locator):
                linked.setdefault(ref, (doc, seed.locator, seed.quote, link))
            if len(linked) >= 2:
                break
        return linked

    def funding_lead(self, key):
        linked = self.funding_citations(key)
        if not linked:
            return ""
        ids = "、".join(_text(ref) for ref in linked)
        return (f"本轮沿论文致谢中的资助号 {ids} 回查。致谢记录了论文的资助线索，"
                f"项目的负责人、依托单位及批准金额仍需对照资助方的原表。 {' · '.join(dict.fromkeys(row[3] for row in linked.values()))}")

    def affiliation_scope_lines(self, key: str, *, include_source: bool = True) -> list[str]:
        """Explain a separately checked appointment without promoting it to scoring evidence."""
        opportunity = self.opportunities[key]
        entity = self.entities.get(opportunity.entity_id)
        if entity is None or opportunity.track is not Track.ACADEMIC:
            return []
        observations = tuple(obs for obs in self.observations if obs.opportunity_id == key)
        candidates = academic_affiliation_candidates(entity, observations, self.config.policy)
        if not candidates:
            return []
        indexed = {candidate.candidate_id: candidate for candidate in candidates}
        diagnosed = []
        for observation in observations:
            if observation.tool != "read_document":
                continue
            for document_id in observation.document_ids:
                document = self.documents.get(document_id)
                if document is None:
                    continue
                ids = document.identifiers
                candidate = indexed.get(ids.get("affiliation_candidate_id"))
                if (ids.get("candidate_scope") != AFFILIATION_SCOPE or candidate is None
                        or ids.get("affiliation_observation_id") != candidate.observation_id
                        or campus_root(document.url, self.config.policy)
                        != campus_root(candidate.url, self.config.policy)):
                    continue
                diagnosed.append(document)
        if not diagnosed:
            return []
        candidates_with_current = []
        for document in diagnosed:
            try:
                text = (self.read_affiliation_document(document.document_id)
                        if self.read_affiliation_document else "")
            except StoreError:
                continue
            if diagnosis := classify_academic_affiliation(document, text, entity, self.run.cutoff_date):
                candidates_with_current.append((diagnosis, document))
        # Multiple reported current units may be concurrent. Keep the scope open if they disagree.
        current_units = {item.current_unit for item, _ in candidates_with_current}
        if len(current_units) == 1:
            diagnosis, document = max(candidates_with_current, key=lambda item: item[0].input_period_closed)
            origin = _named_document_link(document) if include_source else ""
            site = _text(diagnosis.current_unit)
            supplied = _text(entity.primary_unit)
            if diagnosis.input_period_closed:
                until = _text(diagnosis.previous_until)
                since = _text(diagnosis.current_since)
                start = f"自 {since} 年起" if re.fullmatch(r"\d{4}", since) else f"自 {since} 起" if since else ""
                old_end = f"至 {until} 年" if re.fullmatch(r"\d{4}", until) else f"至 {until}"
                return [(f"**任职变更** 官方资料记载其在输入单位{old_end}任职，{start}在{site}任职。"
                        f"本次仍按{supplied}口径评估。{f' {origin}' if origin else ''}"), ""]
            return [(f"**现任单位线索** 官方资料列出的现任单位为{site}。与输入记录的历史关系仍待核实。"
                    f"本次沿用{supplied}。{f' {origin}' if origin else ''}"), ""]
        origin = _named_document_link(diagnosed[0]) if include_source else ""
        return [("**任职待核** 已回读同名官方资料，当前单位或任职时段仍待核实。"
                f"本次沿用输入单位。{f' {origin}' if origin else ''}"), ""]

    def overview(self, keys, *, summary=False):
        lines = self.presales_queue_lines(limit=5) if summary else []
        for key in keys:
            lines.extend(self.heading(key))
            opp = self.opportunities[key]
            score = self.scores.get(key)
            workflow = self.workflow(key)
            association = self.evidence(key, "association")
            plans = self.evidence(key, "intent")
            demands = self.evidence(key, "need")
            funding = self.funding(key)
            assessment = self.presales.get(key)
            if assessment and (score or assessment.action != "identify"):
                decision = f"{assessment.action_label}。{assessment.reason}"
            elif stop := self.exclusion(key):
                decision = stop
            elif workflow and workflow.need.status == "passed" and workflow.pilot:
                tier = "列入优先跟进名单，" if score and score.tier == Tier.PRIORITY else ""
                decision = (f"建议{tier}以{_text(workflow.pilot.process)}为题开展小范围试点准备，"
                            "由使用方确认样品范围、数据授权及验收标准后再安排实施。")
            elif workflow and workflow.intent.status == "passed":
                boundary = f"已核实的建设范围为{_text(workflow.intent_scope)}。" if workflow.intent_scope else ""
                decision = f"建议推进需求确认。{boundary}应由实际使用方提供运行基线、设备与接口资料，再确定试点工序。"
            elif association or plans or demands or funding:
                focus = ("课题组承担的实验任务、建设计划及专项经费" if opp.track == Track.ACADEMIC else
                         "实际研发或质检部门、实验室建设范围及专项预算")
                decision = f"建议将该对象列入待验证名单，当前跟进以核实{focus}为主。确认实际执行单位和同一项目的投入安排后，再判断是否进入方案阶段。"
                if score and score.tier == Tier.PRIORITY:
                    decision = f"建议列入优先跟进名单，优先核实{focus}。根据核实结果确定是否安排方案评估。"
            else:
                decision = "现阶段建议保留为待评估对象。下一轮先确认实际执行单位与具体科研、研发或检测任务，再评估建设和采购条件。"
            lines.extend([f"**评估意见** {decision}", ""])
            lines.extend(self.affiliation_scope_lines(key))
            if association:
                lines.extend([f"**对象依据** {self.finding(association[0], lead=True)}", ""])
            if plans or funding:
                basis = self.finding(plans[0]) if plans else funding
                label = "项目依据" if plans else "科研或财务背景"
                lines.extend([f"**{label}** {basis}", ""])
            if not summary and demands:
                lines.extend([f"**需求依据** {self.finding(demands[0])}", ""])
            if summary:
                lines.extend(self.q_card_coverage_lines(key))
        if len(keys) < len(self.order):
            lines.append("其他评估对象及其跟进意见见[详细报告](report.md)。" if summary else "其他评估对象的依据和行动建议见报告正文。")
        return lines or ["没有形成客户评估。"]

    def brief_basis(self, keys):
        """Present the business implications of the same evidence on one page."""
        lines = []
        for key in keys:
            lines.extend(self.heading(key))
            opp = self.opportunities[key]
            workflow = self.workflow(key)
            planned = bool(workflow and workflow.intent.status == "passed")
            assigned = bool(workflow and workflow.association.status == "passed")
            association = self.evidence(key, "association")
            plans = self.evidence(key, "intent")
            if opp.track == Track.ACADEMIC:
                role = next((claim for claims in self.experiment_groups(key).values() for claim in claims
                             if _CONTRIBUTION.match(claim.fact)), None)
                entity = self.entities.get(opp.entity_id)
                if role:
                    contribution = _contribution_text(role, entity.canonical_name if entity else "")
                    source = _claim_link(self.documents.get(role.document_id), role)
                    text = f"{contribution} {source}".strip() if contribution else self.finding(role)
                    lines.extend([f"**实验任务归属** {text}", ""])
                elif association:
                    text = ("现有资料已能将相关任务对应到团队，可按这一执行单元核实实验能力和建设范围。" if assigned else
                            "研究方向及团队资料已提供核查入口。材料样品的制备、检测地点和作者分工应按具体课题核对。")
                    lines.extend([f"**实验任务归属** {text}", ""])
            elif association:
                text = ("已确认执行单元的相关任务。需求与设备配套评估应围绕该单元的实际工作记录。" if assigned else
                        "主营业务资料支持继续核查相关研发和检验场景。参与建设的基地以及承担配方、中试或批次检测的部门仍待项目资料确认。")
                lines.extend([f"**业务与执行归属** {text}", ""])

            budget = self.funding(key, brief=True)
            if budget and plans:
                lines.extend([f"**资金背景** {budget}", ""])
            if planned:
                lines.extend(["**投入条件** 建设意愿已有依据。方案讨论应以已确认的项目范围为边界，并核实拟投入预算、采购主体和实施节点。", ""])
            elif plans or budget:
                if opp.track == Track.ACADEMIC:
                    text = ("应从立项名单及申请材料核实该课题组的实际申报和建设安排，再核对设备费或改造预算。"
                            if plans else
                            "已披露的研究资助用于定位对应课题。设备购置或平台改造的专项资金，应由项目任务书和核定预算确认。")
                else:
                    text = "应从项目附件核实其中是否配置实验或质检设施，并查验专项预算、采购方及招采时点。"
                lines.extend([f"**建设与投入条件** {text}", ""])
            if stop := self.exclusion(key):
                lines.extend([f"**评估范围** {stop}", ""])
                continue
            if workflow and workflow.need.status == "passed" and workflow.pilot:
                method = _text(workflow.pilot.process)
                lines.extend([f"**试点前提** 建议以{method}为验证对象。实施前由使用方书面确认基准值、试点样品或批次、数据授权及验收要求。", ""])
            elif opp.track == Track.ACADEMIC:
                lines.extend(["**需求验证范围** 选取有代表性的实验批次，记录制样、送测、测量和结果回传各环节的责任方与实际耗时。以持续出现的周转问题或数据交接问题评估试点价值。", ""])
            else:
                lines.extend(["**需求验证范围** 在明确执行部门后，选取一批有代表性的材料样品，复盘取样、检测、复检及放行记录。重点核对耗时集中在哪一环节，以及现有仪器和业务系统怎样交接结果。", ""])
        return lines or ["待确认评估对象后，再核对与其对应的项目及实验资料。"]

    def assessment_scope(self):
        lines = []
        if self.run.material_scope:
            lines.extend([f"本次评估的材料方向为{'、'.join(_text(item) for item in self.run.material_scope)}。", ""])
        if Track.ACADEMIC in self.tracks:
            lines.extend(["学术方向按学者、所在团队和实际实验执行方确定归属。团队资料用于核对身份，论文方法和作者贡献用于识别实验分工，课题组或实验平台的运行记录用于评估持续工作量。", ""])
        if Track.INDUSTRY in self.tracks:
            lines.extend(["产业方向按法人、实施基地和具体项目核对。年报用于确认主营业务和经营规模，项目及采购文件用于核实执行单位、建设标的和投入安排，检测或放行记录用于评估实际工作负荷。", ""])
        lines.extend(["评估依次考察执行主体、建设意愿和可验证需求。试点建议由同一执行单位和项目下的工序记录、实施权限及验收条件共同支撑。", ""])
        lines.extend(self.presales_queue_lines())
        for key in self.order:
            if coverage := self.q_card_coverage_lines(key, detailed=True):
                lines.extend([*self.heading(key), *coverage])
        return lines

    def paper_leads(self, keys):
        academic = {key for key in keys if self.opportunities[key].track == Track.ACADEMIC}
        observations = [obs for obs in self.observations if obs.opportunity_id in academic]
        documents = tuple(self.documents.values())
        leads = defaultdict(dict)
        for key, _, url, *_rest in paper_original_review_rows(observations, documents):
            leads[key][url] = _link(url, "回查论文方法与分工")
        items = {getattr(item, "url", ""): item for obs in observations for item in obs.items}
        for key, title, url, _date, _source, signals, _excerpt, _check in paper_manual_review_rows(
                observations, documents, cutoff=self.run.cutoff_date):
            material = paper_task_material(items[url]) if url in items else ""
            label = f"{title}（{material or signals}）" if title else f"论文线索（{signals}）"
            leads[key].setdefault(url, _link(url, label))
        return leads

    def paper_detail(self, key, already_shown):
        groups = defaultdict(list)
        for claim in self.evidence_candidates(key, "association"):
            doc = self.documents.get(claim.document_id)
            if (doc and doc.doc_type == DocType.PAPER and claim.fact_class != "direction.identity"
                    and (self.traceable is None or claim.claim_id in self.traceable)
                    and _fact_text(claim) not in already_shown):
                groups[paper_identity(doc) or doc.url].append(claim)
        lines = []
        for claims in list(groups.values())[:6]:
            doc = max((self.documents[claim.document_id] for claim in claims),
                      key=lambda item: item.access_level.rank)
            source = _link(doc.url, doc.title or "论文原文")
            lines.extend([f"**{doc.access_level.value_cn}** {source}", ""])
            findings = dict.fromkeys(self.finding(claim) for claim in claims)
            lines.extend(f"- {finding}" for finding in list(findings)[:3])
            lines.append("")
        return lines

    def experiment_groups(self, key):
        groups = defaultdict(list)
        for claim in self.evidence_candidates(key, "association"):
            doc = self.documents.get(claim.document_id)
            if (not doc or doc.doc_type != DocType.PAPER or
                    doc.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}):
                continue
            task = claim.fact_class in MATERIAL_TASK_FACTS or claim.fact_class == "direction.partial"
            if (task or _EXPERIMENT.search(claim.fact)) and not _THEORETICAL.search(claim.fact):
                groups[paper_identity(doc) or claim.document_id].append(claim)
        return groups

    def experiment_paragraphs(self, key):
        entity = self.entities.get(self.opportunities[key].entity_id)
        researcher = entity.canonical_name if entity else ""
        paragraphs = []
        for claims in self.experiment_groups(key).values():
            doc = self.documents.get(claims[0].document_id)
            if self.read_document is not None and doc is not None:
                if doc.document_id not in self.paper_methods:
                    try:
                        self.paper_methods[doc.document_id] = describe_paper_methods(doc, self.read_document(doc.document_id))
                    except StoreError:
                        self.paper_methods[doc.document_id] = []
                if notes := self.paper_methods[doc.document_id]:
                    source = _link(doc.url, "论文方法与致谢")
                    paragraphs.append("".join(_text(note) for note in notes) + (f" {source}" if source else ""))
            contribution = next((claim for claim in claims if _CONTRIBUTION.match(claim.fact)), None)
            methods = [claim for claim in claims if not _CONTRIBUTION.match(claim.fact)]
            paragraphs.extend(self.finding(claim) for claim in methods[:1])
            if contribution:
                text = _contribution_text(contribution, researcher)
                link = _claim_link(self.documents.get(contribution.document_id), contribution)
                paragraphs.append((text + (f" {link}" if link else "")) if text else self.finding(contribution))
        return paragraphs

    def association(self, keys):
        lines = []
        scope = "、".join(_text(item) for item in self.run.material_scope)
        if scope:
            lines.extend([f"关注材料方向为{scope}。", ""])
        leads = self.paper_leads(keys)
        for key in keys:
            lines.extend(self.heading(key))
            opp = self.opportunities[key]
            workflow = self.workflow(key)
            facts = self.evidence_candidates(key, "association")
            if opp.track == Track.ACADEMIC:
                institutional = [claim for claim in facts
                                 if getattr(self.documents.get(claim.document_id), "doc_type", None) != DocType.PAPER]
                identity = next((claim for claim in institutional if _TEAM_IDENTITY.search(claim.fact)), None)
                if not identity:
                    identity = next((claim for claim in facts if claim.fact_class == "direction.identity"), None)
                if identity:
                    lines.extend([f"**学者身份与团队归属** {self.finding(identity)}", ""])
                areas = self.distinct_findings((claim for claim in institutional if claim != identity
                                                and _RESEARCH_FIELDS.search(claim.fact)), limit=2)
                if areas:
                    lines.extend(["**研究方向与既有工作**", ""])
                    for claim in areas:
                        lines.extend([self.finding(claim), ""])
                experiments = self.experiment_paragraphs(key)
                if experiments:
                    lines.extend(["**合作论文中的实验流程与作者分工**", ""])
                    for paragraph in experiments:
                        lines.extend([paragraph, ""])
                    if not workflow or workflow.association.status != "passed":
                        lines.extend(["论文记录为核实实验方法和人员职责提供了直接依据。实验室能力评估仍须落实到实际操作团队，并查验样品来源、测试场所和设备管理记录。对于委托或联合测试，还应确认预约、交样及结果回传由哪一方负责。", ""])
                theory = self.distinct_findings((claim for claim in facts
                                                if getattr(self.documents.get(claim.document_id), "doc_type", None) == DocType.PAPER
                                                and _THEORETICAL.search(claim.fact)), limit=1)
                if theory:
                    lines.extend([f"**计算与理论工作** {self.finding(theory[0], lead=True)}", "",
                                  "这些成果可用于判断研究方向和材料体系的相关性。涉及运行规模的判断，需要由制样、送测及平台预约记录支持，并按同类实验或同一统计期间汇总。", ""])
                if not experiments and (bibliography := [claim for claim in facts if claim.fact_class == "direction.identity"
                                    and getattr(self.documents.get(claim.document_id), "doc_type", None) == DocType.PAPER]):
                    sources = [claim for claim in self.distinct_findings(bibliography, limit=2) if claim != identity]
                    links = " · ".join(link for claim in sources
                                       if (link := _claim_link(self.documents.get(claim.document_id), claim)))
                    if links:
                        lines.extend([
                            (
                                "**论文署名与归属证据** 署名记录可用于交叉核对任职单位。"
                                f"样品制备和测量责任应结合方法、作者贡献及具体实验记录确认。 {links}"
                            ),
                            "",
                        ])
                if not (identity or areas or experiments or theory):
                    lines.extend([self.finding(claim) for claim in self.distinct_findings(facts, limit=2)])
                if papers := self.paper_detail(key, "\n".join(lines)):
                    lines.extend(["**其他论文发现及证据层级**", "", *papers])
            else:
                profile = self.distinct_findings((claim for claim in facts if claim.fact_class not in MATERIAL_TASK_FACTS), limit=2)
                work = self.distinct_findings((claim for claim in facts if claim.fact_class in MATERIAL_TASK_FACTS), limit=3)
                if profile:
                    lines.extend(["**企业主体及业务基础**", ""])
                    for claim in profile:
                        lines.extend([self.finding(claim), ""])
                if work:
                    lines.extend(["**研发、中试与质检任务证据**", ""])
                    for claim in work:
                        lines.extend([self.finding(claim), ""])
                if opp.site not in _UNSET:
                    lines.extend([f"本次现场能力判断以{_text(opp.site)}为范围。集团内其他基地的配置可用于对照，实际执行职责、仪器及采购计划应在该基地复核。", ""])
                if profile and not work and not (workflow and workflow.association.status == "passed"):
                    lines.extend(["主营产品及业务说明了潜在应用方向。进入客户需求评估前，应确认相关工序属于研发、中试还是批次质检，并取得对应部门的任务或运行记录。", ""])
            if self.exclusion(key):
                continue
            if workflow and workflow.association.status == "passed":
                if opp.usage_department not in _UNSET:
                    lines.extend([f"**使用部门** {_text(opp.usage_department)}。", ""])
                continue
            if opp.track == Track.ACADEMIC:
                check = "请拟评估团队提供一项近期代表性实验的样品记录和分工说明。交叉核对论文方法或项目任务书，确认样品由谁制备、在哪个实验室测量，以及该团队承担哪一步。"
                if not facts and not (workflow and workflow.scope_bound):
                    check = "优先通过院系任职公示和团队资料核实学者身份，再以项目任务书、实验记录或论文方法部分确认实际执行任务。"
            else:
                check = "应调阅基地项目文件、实验室职责说明及一份代表性批次记录，确认配方研发、中试验证或批次检测各由哪个部门执行。"
                if not facts and not (workflow and workflow.scope_bound):
                    check = "应先在企业公告和项目文件中确认法人、实施基地和实验室归属，再以生产或检测记录核实执行任务。"
            shown_urls = {getattr(self.documents.get(claim.document_id), "url", None) for claim in facts}
            seed_links = [link for url, link in leads.get(key, {}).items() if link and url not in shown_urls][:4]
            lines.extend([f"**执行归属核实要求** {check}", ""])
            if seed_links:
                lines.extend(["**可优先回读的论文线索**", ""])
                lines.extend(f"- {link}" for link in dict.fromkeys(seed_links))
                lines.append("")
        return lines or ["评估主体待确认，应优先核实学者的任职单位及团队，或企业的法人主体和实施基地。"]

    def intent(self, keys):
        lines = []
        for key in keys:
            lines.extend(self.heading(key))
            stop = self.exclusion(key)
            lines.extend(self.construction_detail(key, stopped=bool(stop)))
            lines.extend(self.funding_detail(key, stopped=bool(stop)))
            lines.extend(self.procurement_detail(key, stopped=bool(stop)))
            if stop and not self.opportunities[key].window_status.closed:
                lines.extend([stop, ""])
        return lines or ["建设意愿应由对应执行单位的立项、改造或采购材料确认。"]

    def construction_detail(self, key, *, stopped):
        lines = ["**建设或改造事项**", ""]
        opp, workflow = self.opportunities[key], self.workflow(key)
        step = workflow.intent if workflow else None
        claims = [claim for claim in self.detail_claims(key, Dimension.WILLINGNESS)
                  if claim.fact_class != _PROCUREMENT_FACT and (claim.claim_id in (step.claim_ids if step else ())
                      or claim.support == Support.REBUTTAL or _LAB_CONTEXT.search(claim.fact)
                      or _PROJECT_CONTEXT.search(claim.fact) or re.search(r"高通量.{0,10}平台|自动化.{0,10}平台", claim.fact))]
        scoped = scope_claims(opp, claims, self.documents)
        bound = [claim for claim in scoped if claim.claim_id in (step.claim_ids if step else ())
                 and claim.support != Support.BACKGROUND and self.documents[claim.document_id].access_level in ORIGINAL_LEVELS]
        lines.extend(self.evidence_block("具名项目的原件", bound))
        if step and step.status == "passed" and workflow.intent_scope:
            lines.extend([f"账本已核建设范围为{_text(workflow.intent_scope)}，所列范围对应当前机会的使用单位和建设标的。", ""])
        elif not stopped:
            finding = ("已有具名建设资料，具体实验范围或实施状态仍待确认。" if bound else
                       "本轮尚未确认目标团队或基地承担的实验室新建、改造或试点任务。")
            lines.extend([finding, ""])
        other = [claim for claim in claims if claim not in bound]
        history = list(self.contextual_claims(key, Dimension.WILLINGNESS, project_history=True))
        background = [*other, *history]
        lines.extend(self.evidence_block("项目及机构背景", background, sources=2))
        if any("环评" in claim.fact or "环境影响" in claim.fact for claim in background):
            lines.extend(["批复可核对生产项目的建设主体、地点及审批事项。实验室配置、使用部门和建设进度要对照工程附件。", ""])
        elif any("申报" in claim.fact for claim in background):
            lines.extend(["申报通知可核对发文单位、申请条件和时间。团队是否列入建设任务要看正式立项或实施名单。", ""])
        elif history:
            lines.extend(["目录和历史资料可回查项目名称、承担方及原载期间。当前建设意愿要用本期文件核对。", ""])
        elif background and not bound:
            lines.extend(["现有披露可定位机构或平台。后续建设任务应落实到具名项目、使用方和实施阶段。", ""])
        if not stopped and not (step and step.status == "passed"):
            check = ("应取得明确对应课题组的立项、改造或采购文件，并向课题组或院系科研管理部门确认职责、任务范围及实施节点。"
                     if opp.track == Track.ACADEMIC else
                     "向基地项目负责人调阅立项批复、工程附件或实施计划，核对是否列有实验或质检设施、接收部门和实际建设节点。")
            lines.extend([f"**人工复核** {check}", ""])
        return lines

    def funding_detail(self, key, *, stopped):
        lines = ["**已披露经费与拟建项目预算**", ""]
        opp = self.opportunities[key]
        claims = self.detail_claims(key, Dimension.PURCHASING_POWER)
        funded = [claim for claim in scope_claims(opp, claims, self.documents)
                  if (claim.fact_class in _FUNDING_FACTS or claim.support == Support.REBUTTAL)
                  and claim.support != Support.BACKGROUND and self.documents[claim.document_id].access_level in ORIGINAL_LEVELS]
        other = [claim for claim in claims if claim not in funded]
        complete = any(claim.fact_class == "purchase.special_purpose_amount_owner_window"
                       and claim.support == Support.SUPPORT for claim in funded)
        lines.extend(self.evidence_block("对应项目的经费原件", funded))
        if not complete and not stopped:
            status = ("可核的经费限于原文披露的项目、金额或归口。本轮尚未核齐实验室专项用途、金额和审批方。" if funded else
                      "本轮尚未核到能对应目标团队或基地的实验室专项预算。")
            lines.extend([status, ""])
        context = list(self.contextual_claims(key, Dimension.PURCHASING_POWER))
        lines.extend(self.evidence_block("资金及经营背景", [*other, *context], sources=2))
        if any(claim.fact_class == "purchase.group_revenue" or claim.claim_scope == "group" for claim in other):
            lines.extend(["年报可以核实披露主体、财年及合并或单体口径。这些数字用于判断经营规模和研发投入，实验室的可用额度需在项目预算中单独核对。", ""])
        if not funded and (lead := self.funding_lead(key)):
            lines.extend([lead, ""])
        if not complete and not stopped:
            who = "课题负责人及财务" if opp.track == Track.ACADEMIC else "实施基地财务和预算负责人"
            lines.extend([f"**人工复核** 请{who}提供任务书的核定预算页或正式设备预算表，对上项目和使用单位，再核设备费科目、可用金额及审批权限。", ""])
        return lines

    def procurement_search_note(self, key):
        tasks = [task for task in self.tasks if task.opportunity_id == key
                 and (task.card_id in {"Q14", "Q15", "Q16"} or
                      (task.params.get("evidence_followup") or {}).get("kind") in
                      {"project_procurement", "procurement_original", "institution_procurement"})]
        ids = {task.task_id for task in tasks}
        related = ids | {task.task_id for task in self.tasks if task.tool == "read_document" and any(
            task.params.get(field) in ids for field in ("search_task_id", "evidence_followup_search_task_id",
                                                       "institution_procurement_search_task_id", "lot_search_task_id"))}
        attempts = [obs for obs in self.observations if obs.opportunity_id == key and obs.task_id in related]
        if any((doc := self.documents.get(doc_id)) and doc.access_level in ORIGINAL_LEVELS
               for obs in attempts for doc_id in obs.document_ids):
            return "已回读采购相关原件，仍未核齐本机会的使用方、标包及有效状态。"
        if any(obs.items for obs in attempts):
            return "已找到采购候选，公告正文或实际使用方仍待核对。"
        if attempts and all(obs.status in {ObsStatus.BLOCKED, ObsStatus.DEGRADED} for obs in attempts):
            return "本轮采购入口受访问限制，需由人工从发布方或采购归口补核。"
        if attempts:
            return "本轮公开回查未得到能对上目标执行单位的采购公告。"
        return "本轮缺少可用的具名采购项目或标包回查结果。"

    def procurement_detail(self, key, *, stopped):
        opp = self.opportunities[key]
        lines = ["**采购窗口与使用归属**", ""]
        claims = [claim for claim in self.detail_claims(key, Dimension.WILLINGNESS)
                  if claim.support != Support.BACKGROUND and bound_procurement(opp, claim)
                  and (not opp.lot_ref or labelled_lot_refs("\n".join(part.quote for part in claim.citations))
                       == {opp.lot_ref.casefold()})]
        window_map = self.config.thresholds.get("window_event_map", {}) or {}
        claims.sort(key=lambda claim: (window_map.get(claim.judgment_key) == opp.window_status.value,
                    self.documents[claim.document_id].event_date or self.documents[claim.document_id].publish_date or ""), reverse=True)
        scope = []
        if opp.buyer not in _UNSET:
            scope.append(f"采购人为{_text(opp.buyer)}")
        if opp.project_ref not in _UNSET:
            scope.append(f"项目编号为 {_text(opp.project_ref)}")
        if opp.lot_ref not in _UNSET:
            scope.append(f"包号为 {_text(opp.lot_ref)}")
        if scope:
            lines.extend(["，".join(scope) + "。", ""])
        if opp.window_status == WindowStatus.UNKNOWN:
            lines.extend([f"采购窗口未知。{self.procurement_search_note(key)}", ""])
        elif opp.window_status == WindowStatus.IN_RESEARCH:
            lines.extend(["已记录项目在研。设备采购意向、公告和开放时点仍待核对。", ""])
        else:
            lines.extend([f"截至本次资料截止日，账本记录的采购状态为{_text(opp.window_status.value_cn)}。", ""])
        lines.extend(self.evidence_block("同一采购事项的原件", claims, sources=2, per_source=1))
        deadline = _window_deadline_text(opp, self.run.cutoff_date)
        if deadline != "—":
            lines.extend([f"公告记录的截止信息为 {_text(deadline)}。", ""])
        if closed := _closed_window_action(opp):
            lines.extend([closed, ""])
        elif not stopped:
            if opp.window_status == WindowStatus.CLOSED_PENDING_RESULT:
                check = "按同一采购人、项目编号和包号找成交、终止或重招公告，核对该窗口的后续结果。"
            elif opp.window_status in {WindowStatus.INTENT, WindowStatus.OPEN_SOLICITATION}:
                check = "从采购人或交易平台核对最新正式公告和更正，确认使用部门、报名截止时刻及是否已发布结果。"
            else:
                check = "先由使用方确认采购归口和项目或标包编号，再对照发布方的采购意向、正式公告及后续状态。"
            lines.extend([f"**人工复核** {check}", ""])
        return lines

    def experiment_probe_paragraphs(self, key):
        entity = self.entities.get(self.opportunities[key].entity_id)
        if entity is None or self.read_document is None:
            return []
        observations = [obs for obs in self.observations if obs.opportunity_id == key]
        try:
            focus = find_experiment_focus(observations, self.documents, self.read_document,
                                          cutoff=self.run.cutoff_date, tasks=(task for task in self.tasks
                                                                             if task.opportunity_id == key))
        except StoreError:
            return []
        if not focus:
            return []
        review = experiment_review(focus, observations, self.tasks, self.documents,
                                   self.evidence_candidates(key, "need"),
                                   names=(entity.canonical_name, *entity.aliases, entity.group_name),
                                   unit=entity.primary_unit, cutoff=self.run.cutoff_date,
                                   read_text=self.read_document)
        if review["verified_claim_ids"]:
            return []
        technique = f"，以论文记载的 {_text(focus.technique)} 表征为核查入口" if focus.technique else ""
        source = _link(self.documents[focus.document_id].url, "核对论文方法和分工")
        lines = [(f"**代表性样品及流程核查** 建议选取同一批 {_text(focus.sample)} 样品{technique}。"
                 f"以制样、送测、实验及结果回传的时间记录为依据，判断实际等待环节与责任单位。{' ' + source if source else ''}"), ""]
        outcomes = {
            "unavailable": "来源未给出可用结果。",
            "no_match": "未检得相关记录。",
            "irrelevant": "返回内容与这批样品或相关表征的实际运行无关。",
            "platform_lead": "有平台或服务线索，仍需核对团队实际交样和上机记录。",
            "batch_lead": "有相关样品和运行线索，仍需核对具体批次、时间点和执行方。",
            "attachment_lead": "同机构页面提供附件入口，可从原件核对批次与运行记录。",
        }
        routes = {"legacy": "此前的运行资料检索", "measurement": "表征与设备入口", "batch": "团队批次入口"}
        if review["observations"]:
            lines.extend(["**现有运行资料的适用性**", ""])
            for item in review["observations"]:
                read_note = "已回读的原件仍不足以确定受阻环节。" if item.get("read_document_ids") else ""
                lines.extend([
                    (
                        f"从{routes[item['phase']]}查得的情况。{outcomes[item['state']]}{read_note}"
                        f" 观察记录 `{_text(item['observation_id'])}`。"
                    ),
                    "",
                ])
        if timeline := review["timeline"]:
            lines.extend([f"**批次 {_text(timeline['batch'])} 的原件记录**", ""])
            for stage, entry in timeline["known"].items():
                doc = self.documents[entry["document_id"]]
                citation = _link(doc.url, f"{doc.document_id} 第 {entry['line']} 行")
                lines.append(f"- {STAGE_LABELS[stage]}记录为 {_text(entry['value'])}。 {citation}".rstrip())
            for stage, entries in timeline["conflicts"].items():
                sources = []
                for entry in entries:
                    doc = self.documents[entry["document_id"]]
                    citation = _link(doc.url, f"{doc.document_id} 第 {entry['line']} 行")
                    sources.append(f"{_text(entry['value'])} {citation}".rstrip())
                lines.append(f"- {STAGE_LABELS[stage]}的时间有冲突或无法排成一致顺序。{' · '.join(sources)}")
            lines.append("")
        elif review["hypotheses"]:
            lines.extend(["**待验证的可能原因**", ""])
            lines.extend(f"- {_text(step)}" for step in review["hypotheses"])
            lines.append("")
        lines.extend([f"**需向实际执行方确认** {_text(review['question'])}", ""])
        return lines

    def need(self, keys):
        lines = []
        for key in keys:
            lines.extend(self.heading(key))
            if self.exclusion(key):
                lines.extend(["该项目的需求评估和试点工作暂停。若出现新的采购或独立改造事项，可按新的范围另行评估。", ""])
                continue
            opp = self.opportunities[key]
            score = self.scores.get(key)
            workflow = self.workflow(key)
            facts = self.evidence_candidates(key, "need")
            for label, dimensions in (
                ("运行负荷及已识别的瓶颈", (Dimension.PAIN,)),
                ("在用设备、系统与集成能力", (Dimension.AUTOMATION, Dimension.INTEGRATION)),
                ("现场实施与数据权限", (Dimension.COMPLIANCE,)),
            ):
                evidence = self.distinct_findings((claim for claim in facts if claim.dimension in dimensions), limit=2)
                if evidence:
                    lines.extend([f"**{label}**", ""])
                    for claim in evidence:
                        lines.extend([self.finding(claim), ""])
            context = self.evidence_block("已找到的设备与流程线索", self.contextual_claims(key, *_TOPICS["need"]))
            if context:
                lines.extend([*context, "请用目标执行单位的仪器清单与样品记录核对适用范围，并区分制度规定的流程和实际等待、复检或交接耗时。", ""])
            if workflow_enabled(self.config, opp.track):
                pilot = workflow.pilot if workflow and workflow.need.status == "passed" else None
            else:
                pilot = build_pilot_plan(opp, self.facts[key], score) if score else None
            if pilot:
                lines.extend([f"**试点范围** 建议首期按{_text(pilot.stage)}开展，验证对象为{_text(pilot.process)}。", ""])
                for label, value in (("实施方式", pilot.action), ("验收指标", pilot.measurement),
                                     ("停止条件", pilot.stop), ("人工接管安排", pilot.takeover)):
                    if value:
                        lines.append(f"- **{label}** {_text(value).rstrip('。')}。")
                lines.append("")
                continue
            observed_bottleneck = any(claim.fact_class in BOTTLENECK_FACTS and claim.support == Support.SUPPORT
                                      for claim in facts)
            if observed_bottleneck:
                lines.extend(["**瓶颈验证方案** 在实际执行单位选择可比样品或连续批次，复核问题的发生频率和影响范围。分别记录等待、人员操作、复测及报告退回的时长，并核实其是否影响下一轮实验或批次放行。", ""])
            elif opp.track == Track.ACADEMIC:
                probe_paragraphs = self.experiment_probe_paragraphs(key)
                method_record = next(((claim, match[0]) for claims in self.experiment_groups(key).values()
                                      for claim in claims if (match := _MEASUREMENT.search(claim.fact))), None)
                if probe_paragraphs:
                    lines.extend(probe_paragraphs)
                elif method_record:
                    experiment, method = method_record
                    source = _claim_link(self.documents.get(experiment.document_id), experiment)
                    lines.extend([f"**候选验证场景** 建议从论文记录的{_text(method)}入手，梳理样品交接和结果回传。"
                                  "合作测试场景应重点统计预约等待、送样和返还数据的间隔。组内测试场景应分别测量上机等待、测试执行与数据处理时间，再据此确定自动化对象。"
                                  + (f" {source}" if source else ""), ""])
                else:
                    lines.extend(["**候选验证场景** 选取有完整记录的材料实验，逐段记录制样、送样、待机、测量及结果使用时间。若耗时集中在跨平台交接，优先评估任务登记与结果回传。若问题集中在仪器环节，优先评估样品准备、排程及重复测量的改进空间。", ""])
            else:
                lines.extend(["**候选验证场景** 选取同类产品的实际批次，对照取样、送检、检测、复检和放行时间，区分设备占用、人工录入和审批等待。由质检人员确认数据交接、异常复核及报告签核责任。", ""])
                lines.extend(["如果检测排队是主要耗时，应优先核实仪器负荷、排序规则和急件处理。如果问题集中在结果查找、复核或签核，应优先验证样品标识、检测文件和放行记录能否形成一致的追溯关系。", ""])
            if not any(claim.dimension in {Dimension.INTEGRATION, Dimension.AUTOMATION} for claim in facts):
                lines.extend(["**设备与系统接入条件** 需要核对在用仪器型号、结果导出方式和样品标识规则，明确实验或质检系统的接收能力。资料核实可用一份经授权的脱敏结果文件，检查字段对应关系、导入限制和异常处理责任。", ""])
            lines.extend(["**试点可行性判断** 建议先取得可重复的运行基线，并由实际使用单位确认样品范围、数据授权和验收责任。首轮验证可比较周转时间、人工处理量及复检或报告退回次数，目标值根据基线与使用方商定。", ""])
        return lines or ["需求要从实际实验或检测环节核实。"]

    def verification_questions(self, key: str) -> list[str]:
        """List internal questions for unresolved dimensions of this opportunity only.

        Args:
            key: Opportunity ID in the frozen report.

        Returns:
            Markdown lines for the detailed report. This step does not contact
            anyone, request documents or change any evidence or score.
        """
        score = self.scores.get(key)
        opp = self.opportunities[key]
        entity = self.entities.get(opp.entity_id)
        if (
            not score
            or not entity
            or score.opportunity_id != key
            or score.track != opp.track
            or entity.track != opp.track
            or not (score.run_id == opp.run_id == entity.run_id == self.run.run_id)
            or self.exclusion(key)
            or opp.window_status == WindowStatus.CLOSED_PENDING_RESULT
            or util.deadline_state(opp.window_deadline, self.run.cutoff_date) == "expired"
        ):
            return []
        heading = "**售前待核问题（仅供内部复核）**"
        if entity.identity_status == "ambiguous":
            return [heading, "", "- 哪份任职或登记原件可以排除同名主体？", ""]
        academic = opp.track == Track.ACADEMIC
        questions = {
            Dimension.DIRECTION: (
                "代表性实验中，课题组和共享平台各自承担了哪些制样或测试步骤？"
                if academic else "哪座基地、哪个部门实际承担这批材料的试制或质检？"
            ),
            Dimension.PAIN: (
                "同类样品每周有多少批，送样到上机通常等待多久，哪些需要复测？"
                if academic else "同类批次从送检到放行耗时多久，等待或返工集中在哪一步？"
            ),
            Dimension.PURCHASING_POWER: (
                "哪份课题任务书列有设备费，金额、执行期和预算归口分别是什么？"
                if academic else "本基地是否有获批的设备专项，核定金额和预算归口是什么？"
            ),
            Dimension.AUTOMATION: "哪些步骤已用设备或软件自动执行，有无脱敏运行记录？",
            Dimension.WILLINGNESS: "本项目有无正式建设或采购文件，最新进度和有效期限如何？",
            Dimension.INTEGRATION: "在用仪器怎样接收样品编号、导出结果，支持哪些接口和格式？",
            Dimension.COMPLIANCE: "谁能授权使用试点数据，部署地点、访问和留存有哪些限制？",
        }
        rows = []
        for dim, question in questions.items():
            result = score.dimensions.get(dim.value)
            if result and RC.R_CONFLICT in result.notes:
                question = "冲突原件的适用单位、项目范围和生效时间分别是什么？"
            elif result and result.anchor is not None:
                continue
            rows.append(f"- **{dim.value_cn}** {question}")
        return [heading, "", *rows, ""] if rows else []

    def follow_up(self, keys, *, detailed=False):
        lines = []
        for key in keys:
            lines.extend(self.heading(key))
            if assessment := self.presales.get(key):
                lines.extend([f"- **{assessment.action_label}** {assessment.next_question}", ""])
                continue
            if stop := self.exclusion(key):
                lines.extend([stop, ""])
                continue
            score = self.scores.get(key)
            opp = self.opportunities[key]
            workflow = self.workflow(key)
            if not score:
                lines.extend(["先确认对方的团队或基地，再进入客户评估。", ""])
                continue
            academic = opp.track == Track.ACADEMIC
            if detailed and (question := self.evidence_question(key)):
                lines.append(question)
            if not workflow or workflow.association.status != "passed":
                action = ("由课题组和涉及的测试平台分别确认一项代表性实验的样品来源、执行地点与人员分工，形成可核对的实验责任记录。" if academic else
                          "联系实施基地的研发或质检负责人，取得设备使用部门、工序职责及一份代表性批次记录，确认需求归属。")
                lines.append(f"- **优先核实执行归属** {action}")
            if not workflow or workflow.intent.status != "passed":
                action = ("向课题及平台管理负责人核实立项、预算科目和实施时间，确认是否有明确的实验设施建设或改造任务。" if academic else
                          "与项目及采购归口核对批准的建设范围、设备清单、专项预算及招采状态，确认是否存在当前可跟进的项目。")
                lines.append(f"- **核实投资及采购条件** {action}")
            if workflow and workflow.need.status == "passed" and workflow.pilot:
                lines.append(f"- **准备试点复核** 以{_text(workflow.pilot.process)}为对象，由使用方确认样品、数据授权、评价指标和实施责任。条件明确后再提交试点计划。")
            elif workflow and workflow.intent.status == "passed":
                lines.append("- **确认验证范围** 已有建设依据，建议由使用方提供实际负荷、处理时间和设备接口资料，再评估一期验证范围及验收责任。")
            elif detailed:
                records = ("同类实验的制样、交样、上机与结果回传记录" if academic
                           else "同类产品的取样、送检、复检与放行记录")
                lines.append(f"- **安排阶段复评** 由使用方提供{records}，逐段记录等待时长、人工操作及异常重做。"
                             "执行归属、投入安排和运行基线均可核对后，再比较候选试点能缩短的环节及使用方的验收条件。")
            if detailed and score.s is not None:
                rank = f"，名单第 {score.rank} 位" if score.rank is not None else ""
                lines.append(f"- **评估记录** 正式评分 {_fmt_num(score.s)} 分{rank}。")
            roles = [role for role in (opp.usage_department, opp.instrument_manager, opp.budget_owner)
                     if role not in _UNSET]
            if roles:
                lines.append(f"- **已知责任方** 可与{'、'.join(_text(role) for role in dict.fromkeys(roles))}核对使用职责或预算安排。")
            lines.append("")
            if detailed:
                lines.extend(self.verification_questions(key))
        for conflict in self.conflicts:
            if conflict.opportunity_id in keys:
                links = dict.fromkeys(_claim_link(self.documents.get(claim.document_id), claim)
                                      for claim_id in conflict.claim_ids if (claim := self.claims.get(claim_id)))
                sources = " · ".join(link for link in links if link)
                lines.append(f"- **证据分歧复核** {self.label(conflict.opportunity_id)}的相关资料需要交叉比对，优先核实执行单位、项目范围及文件日期是否一致。"
                             + (f" {sources}" if sources else ""))
        if not keys:
            track_receipts = self.receipt.get("receipts") or {}
            receipt = track_receipts.get(self.track.value, {}) if self.track and track_receipts else self.receipt
            for row in (receipt.get("clarify_items") or receipt.get("clarifications") or ())[:5]:
                name = _text(row.get("name") or "该候选人")
                unit = _text(row.get("unit") or "单位待补")
                lines.append(f"- 核对{name}（{unit}）的完整姓名与单位后再评估。")
        return lines or ["待取得可核对的对象资料后安排跟进。"]

def render_reader_report(*, run, config, views, track=None, kind="report", traceable=None,
                         read_document=None, read_affiliation_document=None):
    """Render either the decision brief or the fuller customer analysis."""
    track = Track(track) if track else None
    report = _ReaderReport(run, config, views, track, traceable, read_document,
                           read_affiliation_document=read_affiliation_document)
    subject = report.label(report.order[0]) if len(report.order) == 1 else ""
    suffix = "简洁版" if kind == "summary" else "详细版"
    title = f"{subject}｜自主实验室客户评估（{suffix}）" if subject else f"自主实验室客户评估（{suffix}）"
    if kind == "summary":
        keys = report.order[:5]
        overview = report.overview(keys, summary=True)
        remaining = [
            lead
            for key in report.order[5:]
            if isinstance(profile := report.information_profiles.get(key), InformationProfile)
            and profile.opportunity_id == key
            for lead in profile.leads
            if lead.level == 0 and scoring_status(lead, report.scores.get(key)) == "冻结评分已引用"
        ]
        if remaining:
            overview.extend([
                "",
                (
                    f"**冻结引用需复查** 简报未展开的机会中另有 {len(remaining)} 条引用需复查。"
                    "请查看详细版或人工复核表中的疑点。"
                ),
            ])
        sections = (("评估结论", overview), ("主要依据及业务含义", report.brief_basis(keys)),
                    ("后续核实与推进条件", report.follow_up(keys)),
                    ("详细报告", ["[查看详细版](report.md)"]))
    else:
        keys = report.order
        association_title = ("学者、团队与实验归属" if report.tracks == (Track.ACADEMIC,) else "企业业务与执行基地"
                             if report.tracks == (Track.INDUSTRY,) else "评估对象与执行单位")
        sections = (("评估结论", report.overview(keys[:10])), ("评估范围与依据", report.assessment_scope()),
                    (association_title, report.association(keys)),
                    ("实验室建设意愿与采购条件", report.intent(keys)), ("自主实验室需求与试点可行性", report.need(keys)),
                    ("后续核实与推进条件", report.follow_up(keys, detailed=True)),
                    ("证据回查", ["- [查看简洁版](summary.md)",
                                  "- [完整证据、原文定位与评分记录](analysis.json)"]))
    lines = [f"# {title}", "", f"本次评估采用截至 {_text(run.cutoff_date)} 的资料。", ""]
    for label, body in sections:
        lines.extend([f"## {label}", "", "\n".join(body).strip(), ""])
    return "\n".join(lines).rstrip() + "\n"
