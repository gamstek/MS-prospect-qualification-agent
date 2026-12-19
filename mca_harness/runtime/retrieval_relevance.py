"""Screen ordinary university search hits before allocating an original read."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .. import util
from ..config import Policy
from ..domain import (
    DocType,
    Entity,
    ObservationItem,
    Opportunity,
    QueryTask,
    ToolObservation,
    Track,
)
from ..tools.connectors.academic_portal import campus_root
from .candidate_review import campus_life_title, candidate_scope_allowed

KIND = "retrieval_relevance"
MAX_CANDIDATES = 5
SYSTEM = (
    "为同一研究机会和问题选择最值得回读的一份原件。候选数据是宿主提取的固定标签。"
    "优先具体实验活动、实验设施、真实的协作或运行线索，以及与问题用途匹配的主题。"
    "仅有学校署名、泛制度及行政词不能证明相关；实验设施联锁和实验室门禁可能相关。"
    '线索不足时返回 null，只输出 JSON {"selected": 候选编号或 null}。'
)

_THEMES = {
    "materials": re.compile(
        r"材料|合金|陶瓷|复合材料|电池|聚合物|薄膜|materials?|ceramic", re.IGNORECASE
    ),
    "methods": re.compile(
        r"表征|检测|力学|老化|疲劳|光谱|显微|电镜|衍射|characte?ri[sz]|microscop", re.IGNORECASE
    ),
    "workflow": re.compile(
        r"样品|试样|制样|上机|复测|进样|数据回传|制备|specimen|sample", re.IGNORECASE
    ),
    "facility": re.compile(
        r"仪器|平台|实验室|中试|实验中心|laborator|instrument|pilot plant", re.IGNORECASE
    ),
    "operations": re.compile(
        r"设备|联锁|门禁|验收|运行|改造|共享|试点|commission|interlock", re.IGNORECASE
    ),
    "collaboration": re.compile(
        r"合作|联合|课题组|团队|论文|合著|collaborat|co.author", re.IGNORECASE
    ),
    "procurement": re.compile(r"招标|采购|中标|成交|招采|预算|tender|procurement", re.IGNORECASE),
}
_GENERIC_ADMIN = re.compile(
    r"(?:管理系统|业务系统|办公系统).{0,12}(?:演示|培训)|"
    r"(?:安全|管理)(?:规定|守则|须知|制度)|(?:使用|登记|申请)(?:表格|表(?:$|[（(]))",
    re.IGNORECASE,
)
_LAB_ACCESS = re.compile(
    r"实验室.{0,12}(?:联锁|门禁)|(?:联锁|门禁).{0,12}实验室|"
    r"laborator\w*.{0,20}(?:interlock|access control)",
    re.IGNORECASE,
)
_POLLUTED_WEB_HOSTS = frozenset({
    "kyzs.com",
    "hbzkw.com",
    "kaoyan.com",
    "chinakaoyan.com",
    "eol.cn",
    "gaokao.com",
    "dxsbb.com",
    "51test.net",
    "xuexila.com",
    "baike.baidu.com",
    "baike.sogou.com",
    "zhihu.com",
    "36kr.com",
    "163.com",
    "sohu.com",
    "sina.com.cn",
    "qq.com",
    "toutiao.com",
    "baijiahao.baidu.com",
    "huxiu.com",
    "tmtpost.com",
    "ifeng.com",
    "afzhan.com",
})
_POLLUTED_WEB_TITLE = re.compile(
    r"考研招生|自考网|高考志愿|大学排名|院校概况|学校概况|招生简章|录取分数|"
    r"党委书记调整|换帅[!！]|人事任免|专业做VC|创业投资|创投|实习实践基地|校友会排名",
    re.IGNORECASE,
)
_OFFICIAL_CN_SUFFIX = (".edu.cn", ".gov.cn", ".ac.cn")
_DIRECTORY_LISTING_PATH = re.compile(
    r"(?:/(?:xwdt|zhxw|tzgg|xwgg|ggtz|list|index)[/_-]\d+\.s?html?$"
    r"|/(?:xwdt|zhxw|tzgg|xwgg|ggtz)/\d{1,4}\.s?html?$"
    r"|/ShowList(?:\b|\?))",
    re.IGNORECASE,
)


def is_directory_listing_url(url: str) -> bool:
    """Detect paginated news/notice directory listing pages that carry no article body."""
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(str(url or ""))
        path_and_query = parts.path + (f"?{parts.query}" if parts.query else "")
    except ValueError:
        return False
    if "/info/" in path_and_query.lower():
        return False
    return bool(_DIRECTORY_LISTING_PATH.search(path_and_query))


def is_polluted_web_hit(
    url: str,
    title: str,
    snippet: str = "",
    *,
    person_names: Sequence[str | None] = (),
) -> bool:
    """Filter out low-authority portal, exam-prep, VC media, and unrelated PR web hits.

    Official academic/government domains (.edu.cn, .gov.cn, .ac.cn) are never treated
    as polluted by this host/portal filter. Hits that explicitly mention the target
    scholar by name are preserved unless they come from pure exam-prep/encyclopedia sites.
    """
    host = util.domain_of(url)
    if not host or any(host.endswith(suffix) for suffix in _OFFICIAL_CN_SUFFIX):
        return False
    text = f"{util.nfkc(title[:400])} {util.nfkc(snippet[:800])}"
    mentions_person = _mentions(text, person_names)
    matched_host = any(host == bad or host.endswith("." + bad) for bad in _POLLUTED_WEB_HOSTS)
    if matched_host:
        return not mentions_person
    if not mentions_person and _POLLUTED_WEB_TITLE.search(util.nfkc(title[:400])):
        return True
    return False


_OTHER_UNIVERSITY = re.compile(r"[\u4e00-\u9fa5]{2,12}(?:大学|学院|研究院|研究所)")
_SUB_DEPARTMENT = re.compile(
    r"(?:[\u4e00-\u9fa5]{2,12}(?:大学))?([\u4e00-\u9fa5]{2,14}(?:学院|学部|研究院|研究所))"
)
_SHARED_CAMPUS_PLATFORM = re.compile(
    r"分析测试中心|测试中心|实验中心|资产与实验室|实验室管理|仪器共享|共享平台|招标采购|采购中心"
)
_UNRELATED_DEPARTMENT = re.compile(
    r"(?:计算机|软件|网络空间安全|法学|经济管理|经管|外国语|外语|马克思主义|人文|社会科学|"
    r"体育|艺术|新闻|传播|金融|会计|集成电路|微电子|航空发动机|航空科学与工程|宇航|"
    r"自动化科学与电气|电子信息工程|生物与医学工程|医学|交通科学|仪器科学与光电|"
    r"数学科学|空间与环境|飞行|青岛研究院|杭州创新研究院|宁波创新研究院|成都创新研究院)"
)
_OFF_DOMAIN_PAPER = re.compile(
    r"\b(?:feudal|feudalism|e-?commerce|retail\s+price|asphalt\s+concrete|"
    r"road\s+application|marketing|tourism|literature|poetry|accounting|"
    r"sociology|jurisprudence|stock\s+market|monetary\s+policy)\b|"
    r"封建|电子商务|零售价格|沥青混凝土|旅游|文学|诗歌|法学|社会学",
    re.IGNORECASE,
)
_MATERIALS_CORE = re.compile(
    r"material|alloy|thermoelectric|crystal|film|ceramic|battery|polymer|"
    r"catalyst|sample|specimen|spectr|microscop|synthesis|sensor|semiconductor|"
    r"nanoparticle|fuel\s+cell|electrolyte|coating|composite|diffraction|"
    r"材料|晶体|薄膜|热电|催化|电池|表征|合成|仪器|样品|陶瓷|合金|聚合物",
    re.IGNORECASE,
)
_EXPERIMENT = frozenset({"methods", "workflow"})


_DEPT_PREFIX_TRIM = re.compile(r"^.*?(?:大学|为|任|在|于|由|系|是|所属|依托|供职于|就职于)")


def extract_anchored_departments(
    entity: Entity,
    claims: Sequence[object] = (),
) -> tuple[str, ...]:
    """Extract confirmed sub-departments/schools anchored to the target scholar."""
    unit = util.nfkc(entity.primary_unit or "").strip()
    candidates: list[str] = []
    sources: list[str] = [str(entity.group_name or "")]
    attrs = entity.attrs or {}
    for key in ("department", "school", "college", "lab", "execution_unit"):
        if val := attrs.get(key):
            sources.append(str(val))
    for claim in claims:
        status = getattr(getattr(claim, "status", None), "value", getattr(claim, "status", ""))
        key = str(getattr(claim, "judgment_key", "") or "")
        if status == "accepted" and key in {"DIR-IDENTITY", "DIR-MENTION", "DIR-PARTIAL"}:
            sources.append(str(getattr(claim, "fact", "") or ""))
            sources.append(str(getattr(claim, "quote", "") or ""))
    for text in sources:
        if not text:
            continue
        for match in _SUB_DEPARTMENT.finditer(util.nfkc(text)):
            dept = _DEPT_PREFIX_TRIM.sub("", match.group(1).strip()).strip()
            if not dept or len(dept) < 4:
                continue
            if unit and (dept == unit or dept in unit or unit in dept):
                continue
            if _SHARED_CAMPUS_PLATFORM.search(dept):
                continue
            candidates.append(dept)
    return tuple(util.distinct_ordered(candidates))


def is_cross_department_hit(
    item: ObservationItem,
    entity: Entity,
    *,
    anchored_departments: Sequence[str] = (),
) -> bool:
    """Return True when a hit belongs to a different sub-department without naming the person.

    Implements "anchor the person first, then expand with anchors": generic university-wide
    procurement/news from unrelated schools/institutes is filtered out before reading.
    """
    if item.doc_type not in {DocType.PROCUREMENT_NOTICE, DocType.NEWS, DocType.OTHER, DocType.FACILITY_NOTICE}:
        return False
    title = util.nfkc(item.title[:400])
    snippet = util.nfkc(item.snippet[:1000])
    text = f"{title} {snippet}"
    if _mentions(text, (entity.canonical_name, *entity.aliases)):
        return False
    if _SHARED_CAMPUS_PLATFORM.search(title):
        return False
    unit = util.nfkc(entity.primary_unit or "").strip()
    found_depts: list[str] = []
    for match in _SUB_DEPARTMENT.finditer(title):
        dept = match.group(1).strip()
        if len(dept) >= 4 and (not unit or dept != unit):
            found_depts.append(dept)
    if not found_depts:
        return False
    anchored = [util.nfkc(d).strip() for d in anchored_departments if d and len(d.strip()) >= 4]
    if anchored:
        if any(a in d or d in a for a in anchored for d in found_depts):
            return False
        return True
    direction_hit = bool(entity.material_direction and _mentions(text, (entity.material_direction,)))
    if direction_hit:
        return False
    return any(_UNRELATED_DEPARTMENT.search(dept) for dept in found_depts)


def is_off_domain_paper(item: ObservationItem, entity: Entity) -> bool:
    """Return True for obvious non-materials homonym papers (e.g. history, retail, asphalt)."""
    if item.doc_type is not DocType.PAPER:
        return False
    title = util.nfkc(item.title[:400])
    snippet = util.nfkc(item.snippet[:800])
    if not _OFF_DOMAIN_PAPER.search(title):
        return False
    combined = f"{title} {snippet}"
    if _MATERIALS_CORE.search(combined):
        return False
    if entity.material_direction and _mentions(combined, (entity.material_direction,)):
        return False
    return True


@dataclass(frozen=True)
class Relevance:
    """Local relevance signals suitable for an anonymous model payload."""

    verdict: str
    title_themes: tuple[str, ...]
    snippet_themes: tuple[str, ...]
    person: bool
    unit: bool
    exact_topic: bool


def _themes(value: str) -> tuple[str, ...]:
    return tuple(label for label, pattern in _THEMES.items() if pattern.search(value))


def _mentions(text: str, values: Sequence[str | None]) -> bool:
    for value in values:
        if not value or len(value.strip()) < 2:
            continue
        normalized = util.nfkc(value).strip()
        pattern = rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])"
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False


def assess_candidate(
    item: ObservationItem,
    observation: ToolObservation,
    search: QueryTask | None,
    opportunity: Opportunity,
    entity: Entity,
    policy: Policy,
    *,
    connector: str,
) -> Relevance | None:
    """Classify ordinary same-opportunity campus hits without giving them evidence status."""
    if (
        search is None
        or opportunity.track is not Track.ACADEMIC
        or not candidate_scope_allowed(opportunity)
        or entity.entity_id != opportunity.entity_id
        or entity.run_id != opportunity.run_id
        or search.run_id != observation.run_id
        or search.run_id != opportunity.run_id
        or search.opportunity_id != observation.opportunity_id
        or search.opportunity_id != opportunity.opportunity_id
        or search.task_id != observation.task_id
        or search.tool != "search_records"
        or observation.tool != search.tool
        or not observation.status.usable
        or item.source_id not in search.sources
        or connector not in {"bocha", "http_html", "web_discovery"}
        or item.doc_type not in {DocType.NEWS, DocType.OTHER, DocType.PROCUREMENT_NOTICE}
        or not campus_root(item.url, policy)
        or item.identifiers.get("candidate_scope") not in (None, "", "institution_lead")
        or any(
            item.identifiers.get(key)
            for key in (
                "discovery_route",
                "grant_reference",
                "doi",
                "notice_id",
                "project_ref",
                "lot_ref",
                "funding_program",
            )
        )
        or any(
            search.params.get(key)
            for key in (
                "evidence_followup",
                "experiment_probe",
                "academic_discovery",
                "project_seed_document_id",
                "project_evidence_topic",
                "procurement_scope",
            )
        )
        or (search.params.get("filters") or {}).get("origin_document_id")
    ):
        return None
    title = util.nfkc(item.title[:400])
    snippet = util.nfkc(item.snippet[:1200])
    text = f"{title} {snippet}"
    title_themes = _themes(title)
    snippet_themes = _themes(snippet)
    themes = set(title_themes + snippet_themes)
    person = _mentions(text, (entity.canonical_name, *entity.aliases))
    unit = _mentions(text, (entity.primary_unit, entity.group_name))
    exact_topic = _mentions(text, (entity.material_direction,))
    lab_access = bool(_LAB_ACCESS.search(title))
    concrete = bool(
        exact_topic
        or themes & _EXPERIMENT
        or lab_access
        or ("collaboration" in themes and (person or "materials" in themes))
    )
    campus_context = campus_life_title(title)
    general_admin = _GENERIC_ADMIN.search(title) and not person and not exact_topic
    cross_university = bool(
        entity.primary_unit
        and not unit
        and not person
        and any(
            m.group(0) not in ("高校", "大学", "学院", "研究院", "研究所")
            and m.group(0) not in entity.primary_unit
            and entity.primary_unit not in m.group(0)
            for m in _OTHER_UNIVERSITY.finditer(f"{title} {util.nfkc(item.publisher[:120])}")
        )
    )
    if cross_university:
        verdict = "unrelated"
    elif not concrete and (campus_context or general_admin):
        verdict = "unrelated"
    elif concrete and (person or exact_topic or lab_access):
        verdict = "strong"
    else:
        verdict = "ambiguous"
    return Relevance(verdict, title_themes, snippet_themes, person, unit, exact_topic)


def review_payload(search: QueryTask, candidates: Sequence[Relevance]) -> str:
    """Project each numbered hit and question onto fixed labels and booleans."""
    question = f"{search.target_gap[:300]} {str(search.params.get('query') or '')[:300]}"
    return util.canonical_json(
        {
            "question_themes": _themes(question),
            "candidates": [
                {
                    "number": number,
                    "title_themes": candidate.title_themes,
                    "snippet_themes": candidate.snippet_themes,
                    "person_mentioned": candidate.person,
                    "unit_mentioned": candidate.unit,
                    "exact_material_topic": candidate.exact_topic,
                }
                for number, candidate in enumerate(candidates, 1)
            ],
        }
    )


# --------------------------------------------------------------------------- #
# dense multilingual semantic scoring & near-duplicate clustering (local E5)
# --------------------------------------------------------------------------- #
def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na > 0.0 and nb > 0.0 else 0.0


def semantic_relevance_scores(
    profile_text: str, candidates: Sequence[str],
) -> list[float] | None:
    """Score candidates against a profile using the pinned local E5 model.

    Returns cosine similarities in ``[-1, 1]`` or ``None`` when the local
    embedding runtime is unavailable. Callers remain safe without ONNX.
    """
    profile = util.norm_text(profile_text)
    if not profile or not candidates:
        return None
    from .local_embedding import local_embedding

    encoder = local_embedding()
    if encoder is None:
        return None
    texts = [profile, *(util.norm_text(item) or " " for item in candidates)]
    vectors = encoder(texts)
    if len(vectors) != len(texts):
        return None
    query_vec = vectors[0]
    return [_cosine(query_vec, vec) for vec in vectors[1:]]


def cluster_near_duplicates(
    texts: Sequence[str], *, threshold: float = 0.90,
) -> list[int]:
    """Return index of the first representative item for each semantic cluster.

    Uses E5 cosine similarity when available, otherwise character-bigram
    Jaccard similarity — collapsing syndicated reprints across arbitrary hosts
    without domain blacklists.
    """
    if len(texts) <= 1:
        return list(range(len(texts)))
    from .local_embedding import local_embedding

    encoder = local_embedding()
    if encoder is not None:
        vectors = encoder([util.norm_text(t) or " " for t in texts])
        if len(vectors) == len(texts):
            reps: list[int] = []
            for idx, vec in enumerate(vectors):
                if all(_cosine(vec, vectors[r]) < threshold for r in reps):
                    reps.append(idx)
            return reps

    # Stdlib fallback: character bigram Jaccard for CJK/English titles.
    def _bigrams(value: str) -> set[str]:
        norm = util.norm_for_match(value).casefold()
        if len(norm) < 2:
            return {norm} if norm else set()
        return {norm[i:i + 2] for i in range(len(norm) - 1)}

    grams = [_bigrams(t) for t in texts]
    reps = []
    for idx, cur in enumerate(grams):
        if not cur:
            continue
        is_dup = False
        for r in reps:
            other = grams[r]
            union = len(cur | other)
            if union and (len(cur & other) / union) >= threshold:
                is_dup = True
                break
        if not is_dup:
            reps.append(idx)
    return reps


def contrastive_semantic_match(
    excerpt: str,
    positive_prototype: str,
    negative_prototype: str,
    *,
    margin: float = 0.0,
) -> bool | None:
    """Zero-shot E5 contrastive check against positive vs. distractor descriptions.

    Returns ``True`` when ``sim(excerpt, positive) - sim(excerpt, negative) >= margin``,
    ``False`` otherwise, or ``None`` when the local embedding model is unavailable.
    """
    text = util.norm_text(excerpt)
    if not text:
        return None
    scores = semantic_relevance_scores(text, (positive_prototype, negative_prototype))
    if scores is None or len(scores) != 2:
        return None
    return (scores[0] - scores[1]) >= margin
