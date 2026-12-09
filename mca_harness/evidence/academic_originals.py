"""Narrow facts that can be retained from exact university originals."""

import re
from collections.abc import Mapping
from datetime import date, timedelta, timezone
from urllib.parse import urlsplit

from .. import util
from ..config import Config
from ..domain import (
    AccessLevel, CitationExcerpt, ClaimProposal, Dimension, DocType, DocumentVersion, Entity, Support,
)


_RESEARCH_FUNDING = re.compile(
    r"^(?:(?:该|本|这|此)项?|上述)?(?:研究(?:工作|成果)?|工作|成果|课题)"
    r"(?:已)?(?:得到|获得|获|受到|接受|受)(?P<award>.{4,360}?)(?:的)?(?P<kind>资助|支持)[。！？]?$"
)
_FUNDING_CODE = re.compile(
    r"(?:[（(][^（）()]{0,180}|(?:编号|批准号)\s*[:：]?\s*)"
    r"(?<![a-z0-9])(?=[a-z0-9-]{5,38}(?:[；;，,、\s）)]|$))(?=[a-z0-9-]*\d)"
    r"(?:\d{6,16}|[a-z0-9]+(?:-[a-z0-9]+)+|\d[a-z0-9]{5,20})(?![a-z0-9-])", re.I,
)
_FUNDING_CONTEXT = re.compile(r"经费|基金|资助|(?:科研|研发|科技)(?:计划|专项|项目)")
_FUNDING_PROSPECTIVE = re.compile(r"拟获|拟资助|有望|拟申请|正在申报|征求意见|资助标准|最高可|不超过")
_RESEARCH_ACTION = re.compile(r"以[^，,。]{2,45}为研究对象|开展|完成|实施|进行了|采用|利用|构建|揭示|提出")
_RESEARCH_PROSPECTIVE = re.compile(r"(?:尚未|仍未|拟|计划|将|预计)[^，,。]{0,12}(?:开展|实施|采用|使用|运用|构建|测试|表征)")
_RESEARCH_COMPLETED = re.compile(r"已完成|完成(?:了)?|进行了|开展了|测得|观察到|观察了|获得|得到|揭示|验证了|(?:试验|实验|测试|检测)结果")
_EXPERIMENT_SAMPLE = re.compile(
    r"以(?P<subject>[^，,。；]{3,42}?)为(?:研究|试验|测试|检测|表征|观察)对象"
    r"|(?:对|将|选用|选取)(?P<sample>[^，,。；]{2,34}?(?:试样|试件|样品|样本))(?=\s*[,，]|进行|开展|采用|使用|运用|利用|结合|通过|借助)"
)
_MATERIAL_SAMPLE = re.compile(r"材料|试样|试件|样品|样本|分子筛|薄膜|涂层|粉体|浆料|晶体|合金|陶瓷|电极|纤维|金属|颗粒|岩芯|煤样|溶液")
_NONSPECIFIC_SAMPLE = re.compile(
    r"^(?:(?:该|上述|所取|所制)(?:的)?)?(?:材料|试样|试件|样品|样本)$|(?:方案|流程|规范|系统|设备|工具|算法)$"
)
_REFERENCED_METHOD = re.compile(r"文献|前人|他人|同行|其他团队|另一团队|外部数据|公开数据|方法对比")
_EXPERIMENT_METHOD = re.compile(
    r"(?:采用|使用|运用|利用|结合|通过|借助)[^。；，,]{0,22}?"
    r"(?:原位[^。；，,]{0,12}成像|低剂量成像|电子显微(?:镜|成像|表征)|X射线(?:衍射|光谱)|"
    r"拉曼光谱|红外光谱|质谱|色谱|差示扫描量热|热重分析|核磁共振|纳米压痕|"
    r"(?:原子力|扫描电子|透射电子)显微镜|拉伸试验|压缩试验|疲劳试验|力学性能测试|金相分析|"
    r"\b(?:SEM|TEM|STEM|XRD|Raman|FTIR|DSC|TGA|AFM|ICP-MS)\b)", re.I,
)
PROFILE_SNAPSHOT = "ACADEMIC_PROFILE_SNAPSHOT"
_FACULTY_DIRECTORY = re.compile(r"(?:师资队伍|在职教工|教师主页|专任教师|教职人员|在职人员|faculty directory|academic staff)", re.I)
_CURRENT_APPOINTMENT = re.compile(
    r"^(?:\d{4}(?:[./年]\d{1,2}月?)?\s*[-–—~～]?\s*(?:至今|present)\s*[,，:： -]*|"
    r"(?:现任|现为|目前任职于)\s*)", re.I,
)
_FACULTY_ROLE = re.compile(r"(?:副?教授|副?研究员|讲师|博士生导师|professor|research fellow|lecturer)", re.I)
_PROFILE_TITLE_SEPARATOR = re.compile(r"[·|｜:：—]|-{2,}|\s+[-–]\s+|_{1,}")
_RESEARCH_WEBSITE = re.compile(
    r"(?im)^[ \t]*(?:课题组|研究组|团队|实验室)(?:网站|主页|网页)[ \t]*[:：][ \t]*"
    r"((?:https?://)?[a-z0-9.-]+\.[a-z]{2,}(?:/[^\s<>'\"，。；、]*)?)"
)


def university_original_matches(document, text, entity, config) -> bool:
    """Check that a public original is published by the scholar's institution."""
    from ..tools.connectors.academic_portal import campus_root, institution_labels, publisher_matches

    if (document.run_id != entity.run_id or document.source_id not in {"S29", "S33"}
            or document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or not entity.primary_unit or not campus_root(document.url, config.policy)):
        return False
    if publisher_matches(entity.primary_unit, document.title, text, document.publisher):
        return True
    # Some faculty sites put the university and the scholar in one page-title field.
    heading = re.split(r"[-—–_|｜·]", util.nfkc(document.title or ""), maxsplit=1)[0]
    names = (entity.canonical_name, *entity.aliases)
    has_profile_label = re.search(r"中文主页|英文主页|个人主页|教师主页|faculty profile",
                                  document.title or "", re.I)
    if (has_profile_label and academic_profile_has_subject(document, text, entity)
            and any(util.norm_for_match(heading).casefold() == util.norm_for_match(unit + name).casefold()
                    for unit in institution_labels(entity.primary_unit) for name in names if name)):
        return True
    # Some faculty directories have generic navigation and omit the school name in the header.
    lines = text.splitlines()
    if (not academic_profile_has_subject(document, text, entity)
            or not any(_FACULTY_DIRECTORY.search(line) for line in lines[:90])):
        return False
    units = tuple(util.norm_for_match(unit).casefold() for unit in institution_labels(entity.primary_unit))
    for line in lines:
        line = util.nfkc(line.strip())
        appointment = _CURRENT_APPOINTMENT.match(line)
        if not appointment:
            continue
        role = line[appointment.end():]
        current = util.norm_for_match(role).casefold()
        if _FACULTY_ROLE.search(role) and any(current.startswith(unit) for unit in units):
            return True
    return False


def _academic_fetch_day(document) -> date | None:
    fetched = util.parse_datetime(getattr(document, "fetched_at", None))
    if fetched is None or fetched.tzinfo is None:
        return None
    return fetched.astimezone(timezone(timedelta(hours=8))).date()


def academic_snapshot_available(document, cutoff: str | date | None) -> bool:
    deadline = util.parse_date(cutoff)
    day = util.parse_date(getattr(document, "publish_date", None)) or _academic_fetch_day(document)
    return not (deadline and day and day > deadline)


def academic_snapshot_day(document, cutoff: str | date | None) -> date | None:
    return _academic_fetch_day(document) if academic_snapshot_available(document, cutoff) else None


def profile_direction_observed_day(claim, document, cutoff: str | date | None) -> date | None:
    """A verified profile can date a direction mention by the observed snapshot."""
    if (getattr(claim, "judgment_key", "") == "DIR-MENTION"
            and getattr(claim, "validated_anchor", None) == 1
            and getattr(claim, "support", None) == Support.SUPPORT
            and PROFILE_SNAPSHOT in (getattr(claim, "reasons", ()) or ())
            and getattr(document, "source_id", "") in {"S29", "S33"}
            and getattr(document, "doc_type", None) in {DocType.NEWS, DocType.OTHER}
            and getattr(document, "access_level", None) in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}):
        return academic_snapshot_day(document, cutoff)
    return None


def academic_profile_has_subject(
    document: DocumentVersion, original: str, entity: Entity, *, verified_group_site: bool = False,
) -> bool:
    """Check that a profile's heading identifies the scholar whose details are being read."""
    if document.doc_type not in {DocType.NEWS, DocType.OTHER}:
        return False
    names = {util.norm_for_match(name).casefold() for name in (entity.canonical_name, *entity.aliases) if name}
    title = util.nfkc(document.title or "")
    heading = _PROFILE_TITLE_SEPARATOR.split(title, maxsplit=1)[0]
    role = _FACULTY_ROLE.search(heading)
    if role:
        heading = heading[:role.start()]
    for line in original.splitlines()[:45]:
        field, colon, label = util.nfkc(line).partition(":")
        if colon and field.strip() in {"姓名", "教师姓名"}:
            return util.norm_for_match(label).casefold() in names
        if util.norm_for_match(field).casefold() in names:
            return True
    name = util.norm_for_match(heading).casefold()
    if name not in names:
        return False
    # Navigation-heavy institution sites may place the faculty header well below the first menu.
    for line in original.splitlines()[45:180]:
        field, colon, label = util.nfkc(line).partition(":")
        if colon and field.strip() in {"姓名", "教师姓名"}:
            return util.norm_for_match(label).casefold() in names
        if util.norm_for_match(field).casefold() in names:
            return True
    return (name in util.norm_for_match(original[:4000]).casefold()
            or (verified_group_site and role is not None))


def faculty_research_links(original: str) -> tuple[tuple[str, str], ...]:
    """Extract explicitly labelled research site links, including a bare hostname."""
    return tuple((match[1].rstrip(".,;)）]"), match[0]) for match in _RESEARCH_WEBSITE.finditer(original))


def faculty_research_link(document, original, entity, config, *, cutoff, value: str, quote: str) -> str:
    """Allow a campus link quoted verbatim from the scholar's own official profile."""
    from ..tools.connectors.academic_portal import campus_root
    from ..runtime.academic_seeds import grant_campus_entry_url

    if (entity is None or not isinstance(value, str) or not isinstance(quote, str) or not value or len(value) > 300
            or len(quote) > 600 or quote not in original
            or not academic_snapshot_available(document, cutoff)
            or not university_original_matches(document, original, entity, config)
            or not academic_profile_has_subject(document, original, entity)):
        return ""
    explicit_url = any(match.rstrip(".,;)）]") == value
                       for match in re.findall(r"https?://[^\s<>'\"，。；、]+", quote))
    if not explicit_url and value not in {site for site, _ in faculty_research_links(quote)}:
        return ""
    url = grant_campus_entry_url(value if explicit_url else f"https://{value}", config.policy)
    if (url and util.url_key(url) != util.url_key(document.url)
            and campus_root(url, config.policy) == campus_root(document.url, config.policy)):
        return url
    return ""


def faculty_site_profile_origin(
    document: DocumentVersion, entity: Entity, config: Config, *, cutoff: str | date | None,
    documents: Mapping[str, DocumentVersion], texts: Mapping[str, str],
) -> DocumentVersion | None:
    """Find the verified faculty original that explicitly names this profile's group site."""
    from ..tools.connectors.academic_portal import campus_root

    if (document.run_id != entity.run_id or document.source_id not in {"S29", "S33"}
            or document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or not campus_root(document.url, config.policy)):
        return None
    target = urlsplit(document.url)
    for origin in documents.values():
        if (not isinstance(origin, DocumentVersion) or origin.document_id == document.document_id
                or origin.source_id not in {"S29", "S33"}):
            continue
        original = texts.get(origin.document_id, "")
        for value, quote in faculty_research_links(original):
            link = faculty_research_link(
                origin, original, entity, config, cutoff=cutoff, value=value, quote=quote,
            )
            if not link:
                continue
            root = urlsplit(link)
            path = root.path.rstrip("/")
            if target.hostname != root.hostname:
                continue
            if root.query:
                if target.path.rstrip("/") == path and target.query == root.query:
                    return origin
            elif target.path.rstrip("/") == path or target.path.startswith(path + "/"):
                return origin
    return None


def _team_on_university_original(document, text, entity, opportunity, config):
    host = util.domain_of(document.url)
    if (entity is None or opportunity is None or str(entity.track) != "academic"
            or entity.entity_id != opportunity.entity_id
            or document.run_id != entity.run_id or document.run_id != opportunity.run_id
            or document.source_id not in {"S33", "S29"} or not document.publish_date
            or document.doc_type is not DocType.NEWS
            or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not host.endswith(".edu.cn")):
        return None
    name, university = entity.canonical_name, entity.primary_unit
    if not name or not university or not opportunity.execution_unit:
        return None
    if document.source_id == "S29":
        from ..tools.connectors.academic_portal import publisher_matches

        directory = config.sources.get("S33")
        entries = directory.supports.get("directories", ()) if directory else ()
        root = ".".join(host.split(".")[-3:])
        registered = any(util.norm_for_match(university) in {util.norm_for_match(unit) for unit in entry.get("units", ())}
                   and any(".".join(util.domain_of(entry.get(field, "")).split(".")[-3:]) == root
                           for field in ("faculty", "projects"))
                   for entry in entries)
        if not (registered or publisher_matches(university, document.title, text, document.publisher)):
            return None
    title = r"(?:教授|副教授|研究员|副研究员|老师)?"
    return re.compile(rf"{re.escape(university)}[^。！？；，,]{{0,32}}{re.escape(name)}{title}"
                      rf"(?:[、和与及][\u4e00-\u9fff·]{{2,5}}{title}){{0,3}}(?:研究)?(?:课题组|团队)")


def university_research_funding_fact(document, text, entity, opportunity, config):
    """A university's funded research is a weak signal for the named team."""
    if (not config.thresholds.get("qualification.bounded_weak_evidence", False)
            or not (team := _team_on_university_original(document, text, entity, opportunity, config))):
        return None
    team_quote = None
    for line_number, line in enumerate(text.splitlines(), 1):
        for match in re.finditer(r"[^。！？]+[。！？]?", line):
            quote = match[0].strip()
            if not quote or len(quote) > 400:
                continue
            team_match = team.search(quote)
            if (team_match and _RESEARCH_ACTION.search(quote[team_match.end():])
                    and not _RESEARCH_PROSPECTIVE.search(quote[team_match.end():])):
                team_quote = CitationExcerpt(quote, f"研究团队与实际工作 · 第 {line_number} 行")
            elif re.search(r"(?:团队|课题组)[^。]{0,30}", quote) and _RESEARCH_ACTION.search(quote):
                # A later attribution can change which work the generic funding sentence refers to.
                team_quote = None
            if (not team_quote or not (funding := _RESEARCH_FUNDING.fullmatch(quote))
                    or _FUNDING_PROSPECTIVE.search(funding["award"])
                    or (funding["kind"] == "支持" and not _FUNDING_CONTEXT.search(funding["award"]))
                    or not _FUNDING_CODE.search(funding["award"])):
                continue
            project_ref = opportunity.project_ref
            if project_ref and not util.citations_match_project_ref((team_quote.quote, quote), project_ref):
                continue
            return ClaimProposal(
                judgment_key="PUR-WEAK", dimension=Dimension.PURCHASING_POWER, support=Support.SUPPORT,
                fact=f"校方原文所述{entity.canonical_name}团队参与的该项研究已获得具名科研项目支持。",
                quote=quote, locator=f"研究资助声明 · 第 {line_number} 行",
                additional_citations=(team_quote,), document_id=document.document_id, source_id=document.source_id,
                applicable_unit=opportunity.execution_unit, fact_class="purchase.weak_signal",
            )
    return None


def is_university_research_funding_fact(proposal, document, text, entity, opportunity, config):
    """Confirm the precise weak proposition and both quotes from the original."""
    if (entity is None or opportunity is None or proposal.judgment_key != "PUR-WEAK"
            or str(proposal.support) != Support.SUPPORT.value):
        return False
    expected = university_research_funding_fact(document, text, entity, opportunity, config)
    return bool(expected and proposal.fact == expected.fact and proposal.applicable_unit == expected.applicable_unit
                and proposal.claim_scope == expected.claim_scope
                and tuple(c.quote for c in proposal.citations) == tuple(c.quote for c in expected.citations))


def university_sample_method_fact(document, text, entity, opportunity, config):
    """Use a named team's actual material and analysis as partial integration evidence."""
    if (not config.thresholds.get("qualification.bounded_partial_evidence", False)
            or not (team := _team_on_university_original(document, text, entity, opportunity, config))):
        return None
    for line_number, line in enumerate(text.splitlines(), 1):
        for match in re.finditer(r"[^。！？]+[。！？]?", line):
            quote = match[0].strip()
            if len(quote) > 400 or not (team_match := team.search(quote)):
                continue
            work = quote[team_match.end():]
            sample = _EXPERIMENT_SAMPLE.search(work)
            if not sample or not _RESEARCH_COMPLETED.search(work) or _RESEARCH_PROSPECTIVE.search(work):
                continue
            material = sample["subject"] or sample["sample"]
            if not _MATERIAL_SAMPLE.search(material) or _NONSPECIFIC_SAMPLE.search(material):
                continue
            if not (method := _EXPERIMENT_METHOD.search(work, sample.end())):
                continue
            if _REFERENCED_METHOD.search(work[sample.end():method.end()]):
                continue
            if opportunity.project_ref and not util.citations_match_project_ref((quote,), opportunity.project_ref):
                continue
            analysis = re.sub(r"^(?:采用|使用|运用|利用|结合|通过|借助)", "", method[0]).strip()
            return ClaimProposal(
                judgment_key="INT-PARTIAL", dimension=Dimension.INTEGRATION, support=Support.SUPPORT,
                fact=f"校方原文明确有{entity.canonical_name}参与的团队研究以{material}为材料，采用{analysis}。",
                quote=quote, locator=f"研究团队、材料与表征方法 · 第 {line_number} 行",
                document_id=document.document_id, source_id=document.source_id,
                applicable_unit=opportunity.execution_unit, fact_class="integration.partial",
            )
    return None


def is_university_sample_method_fact(proposal, document, text, entity, opportunity, config):
    """Guard the narrow original-grounded claim from arbitrary low-anchor proposals."""
    if proposal.judgment_key != "INT-PARTIAL" or str(proposal.support) != Support.SUPPORT.value:
        return False
    expected = university_sample_method_fact(document, text, entity, opportunity, config)
    return bool(expected and proposal.fact == expected.fact and proposal.applicable_unit == expected.applicable_unit
                and proposal.claim_scope == expected.claim_scope
                and tuple(c.quote for c in proposal.citations) == tuple(c.quote for c in expected.citations))


def university_original_facts(document, text, entity, opportunity):
    if (str(entity.track) != "academic" or document.source_id != "S33" or not document.publish_date
            or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not util.domain_of(document.url).endswith(".edu.cn")):
        return []
    name, university = entity.canonical_name, entity.primary_unit
    if not name or not university:
        return []
    title = util.norm_text(document.title or "")
    result = {}
    for line in text.splitlines():
        for sentence in re.split(r"[。！？；]", line):
            quote = sentence.strip()
            if len(quote) < 10 or len(quote) > 450 or name not in quote:
                continue
            named = re.escape(name)
            affiliation = re.search(
                rf"{named}[，,、\s]*(?:是|为|系)?\s*{re.escape(university)}[^，,。；]{{0,25}}"
                r"(?:教授|副教授|研究员|博士生导师|硕士生导师|教师)", quote)
            if affiliation and "identity" not in result:
                result["identity"] = ClaimProposal(
                    judgment_key="DIR-IDENTITY", dimension=Dimension.DIRECTION, support=Support.SUPPORT,
                    quote=quote, fact=f"校方原文载有{name}在{university}的学术身份。",
                    locator="校方原文署名及职务段", document_id=document.document_id,
                    source_id=document.source_id, applicable_unit=opportunity.execution_unit,
                    claim_scope="institution", fact_class="direction.identity",
                )
            lead = re.search(rf"{named}(?:教授|研究员|老师)?[^，,。；]{{0,12}}(?:主持|牵头|负责|领衔)", quote)
            if not lead or not re.search(r"项目|课题|基金|计划|立项|支持|验收|结题|获奖", f"{title} {quote}"):
                continue
            quoted_title = r"[《“「\"]([^》”」\"]{8,85})[》”」\"]"
            main_title = re.match(r"[^《“「\"]{0,40}" + quoted_title, quote[lead.end():])
            continued_title = re.search(
                r"(?:获批|获得|获)[^。；]{0,35}(?:延续|滚动)资助[^《“「\"]{0,65}"
                r"(?:开展|实施)\s*" + quoted_title, quote[lead.end():])
            for match in (main_title, continued_title):
                if not match or (project := match[1]) in result or len(result) >= 3:
                    continue
                result[project] = ClaimProposal(
                    judgment_key="WIL-TASK", dimension=Dimension.WILLINGNESS, support=Support.BACKGROUND,
                    quote=quote, fact=f"校方原文记载{name}负责的项目《{project}》。",
                    locator="校方原文项目归属段", document_id=document.document_id,
                    source_id=document.source_id, applicable_unit=opportunity.execution_unit,
                    fact_class="willingness.owned_task",
                )
    return list(result.values())
