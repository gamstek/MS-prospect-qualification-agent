"""Recover narrow discovery anchors from attributed official academic originals."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .. import util
from ..config import Config
from ..domain import AccessLevel, DocType, DocumentVersion, Entity, ObservationItem, Opportunity, Track
from ..tools.academic_funding import (
    INDEX_FUNDING_RECORDS, index_funding_line, index_funding_records,
)
from ..tools.connectors.academic_portal import (
    campus_root, faculty_candidate_campus, institution_mentioned, publisher_matches,
)


_SENTENCE = re.compile(r"[^。！？；]+[。！？；]?")
_PROJECT_TITLE = re.compile(
    r"[《“「『\"\uFF02]([^》”」』\"\uFF02\n]{6,100})[》”」』\"\uFF02]"
    r"|(?:项目|课题)(?:名称|题名)[ \t]*[:：][ \t]*([^，,。；;：:\n]{6,100})"
)
_FUNDING_ACTION = re.compile(
    r"(?<!未)(?:获批|获准|获立项|获得[^。；]{0,35}?资助|获[^，,。；]{0,20}?资助)"
    r"|(?:批准|通过|公示|公布|下达|列入)[^，,。；]{0,14}?(?:立项|资助名单|资助计划|项目清单)"
    r"|(?<!未)(?:予以资助|正式立项|批准资助|立项公示|资助公示)"
)
_GRANT_PROGRAM = re.compile(
    r"青年科学基金项目\s*[A-CＡ-Ｃ]\s*类(?:延续资助)?"
    r"|国家(?:杰出青年|优秀青年|自然)科学基金(?:重点|联合基金|重大|面上)?项目"
    r"|(?:国家|[^，,。；：:\n]{2,12}[省市区县])(?:重点研发计划|自然科学基金|科技(?:重大专项|计划|攻关计划|创新计划|支撑计划))"
    r"|(?:重点研发计划|自然科学基金|科技(?:重大专项|计划|攻关计划|创新计划|支撑计划))"
)
_NAMED_FUNDING_PROGRAM = re.compile(
    r"(?:国家自然科学基金(?:委)?\s*)?(?:创新研究群体|卓越研究群体|基础科学中心)(?:项目)?"
    r"|国家自然科学基金(?:委)?\s*(?:重大研究计划|联合基金|重大项目|重点项目)"
)
_PROFILE_GRANT_AWARD = re.compile(
    r"(?:\(\d+\)\s*|\d+[.、]\s*)?(?:(?P<year>20\d{2})\s*年\s*)?"
    r"(?:国家自然科学基金(?:委)?\s*)?(?:国家)?"
    r"(?P<program>(?:杰出青年|优秀青年)科学基金)(?:项目)?(?:资助)?获得者[。；;.]?"
)
_YEAR = re.compile(r"(?<!\d)(20\d{2})\s*年")
_FIELD_CODE = re.compile(
    r"(?<![A-Za-z0-9-])((?=[A-Za-z0-9_-]{2,20}\s*(?:工作面|中试线|示范线|试验段|试验点|试验区))"
    r"[A-Za-z]*\d[A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*\s*(?:工作面|中试线|示范线|试验段|试验点|试验区))",
    re.IGNORECASE,
)
_SITE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9·]{2,30}?(?:煤矿|矿井|矿区|选矿厂|选煤厂|冶炼厂|钢厂|"
    r"电厂|化工厂|工厂|示范基地|实验基地|试验基地|中试基地|生产基地|工业园区)"
)
_SITE_PREFIX = re.compile(r"(?:选定|位于|建在|落地|进入|进驻|赴|使其在|依托|联合|在)")
_ACTUAL_TRIAL = re.compile(
    r"(?:开展|实施|完成|进行了|通过)[^。！？；]{0,25}?"
    r"(?:工业性?试验|现场试验|工程试验|中试验证|示范运行)"
    r"|(?:工业性?试验|现场试验|工程试验|中试验证|示范运行)(?:期间|过程中|取得|实现|结果)"
)
_PROSPECTIVE_TRIAL = re.compile(r"(?:尚未|还未|未|拟|将|计划|预计|准备|待)[^，,。！？；]{0,14}$")
_PUBLISHER_LABEL_SUFFIXES = {"", "官网", "官方网站", "新闻网", "新闻中心", "科技处", "科研处", "科研院"}
_FUNDING_HEADING = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*[.、]?\s+)?(?P<head>acknowledg(?:e)?ments?|funding(?: information| statement| support)?"
    r"|致谢|经费来源|资助信息|基金项目|资助声明)\s*(?:[:：]\s*|$)", re.I | re.M,
)
_NEXT_SECTION = re.compile(
    r"^\s*(?:author\s*contribut\w+|competing\s*interest\w*|conflicts?\s*of\s*interest|data\s*availability"
    r"|references|supplementary\s*(?:materials?|information)|作者贡献|利益冲突|数据可用性|参考文献|附录"
    r"|acknowledg(?:e)?ments?|funding(?: information| statement| support)?|致谢|经费来源|资助信息|【正文节[^\n]+】)\s*[:：]?\s*$",
    re.I | re.M,
)
_SUPPORT = re.compile(r"(?:supported|funded)\s*by|financial\s*support|(?:资助|经费|基金)(?:来源|编号|项目)"
                      r"|(?:获|得到|接受|受).{0,20}资助", re.I)
_AWARD_CONTEXT = re.compile(r"fund|grant|project|program|foundation|award|课题|项目|经费|计划|基金|资助", re.I)
_FUNDING_CLAUSE_BOUNDARY = re.compile(r"[)）；;。!?！？]|(?:\r?\n[ \t]*){2,}")
_AWARD_LABEL = re.compile(r"(?:grant|award|project|contract|funding)\s*(?:no(?:s\.?|\.)?|number(?:s)?|id)s?\s*[:：.#]?"
                          r"|(?:项目|课题|基金|资助)(?:编号|号|代码)|批准号", re.I)
_AWARD_TOKEN = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9/_.]{2,38})[A-Za-z0-9]")
_PROFILE_PROJECT_HEADING = re.compile(r"(?:科研项目|研究项目|承担.{0,12}项目|主持.{0,12}项目)(?:\s*[(（][^()（）]*[)）])?\s*[:：]?")
_PROFILE_PROJECT_NUMBER = re.compile(r"(?<![A-Za-z0-9.-])(?:\d{8,12}|(?:\d{4})?[A-Z]{2,5}-?\d{5,12})(?![A-Za-z0-9.-])")
_PROFILE_PROJECT_OWNER = re.compile(
    r"(?:负责人|主持人|牵头人)\s*(?:[:=]|为|是)\s*(?P<labelled>[^,。;:()，；（）]{2,36})"
    r"|(?:项目(?:共同)?负责人|课题负责人|主持人|牵头人)\s*(?P<adjacent>[\u3400-\u9fff]{2,8})(?=[,。;()]|$)"
    r"|由\s*(?P<acting>[^,。;:()，；（）]{2,36}?)\s*(?:主持|牵头|负责)(?=[,。;()]|$)"
)
_PROFILE_OWNER_TITLE = re.compile(r"(?:副?教授|副?研究员|(?:高级)?工程师|博士|院士|老师)$")
_INSTRUMENT_TOPICS = (
    (re.compile(r"electron\s*microscop(?:y|e)|电子显微(?:镜|成像|表征|学)|(?:透射|扫描)电镜", re.I), "电子显微镜"),
    (re.compile(r"x[- ]?ray\s+diffraction|X射线衍射", re.I), "X射线衍射仪"),
    (re.compile(r"raman\s+spectroscop(?:y|e)|拉曼光谱", re.I), "拉曼光谱仪"),
    (re.compile(r"atomic\s+force\s+microscop(?:y|e)|原子力显微", re.I), "原子力显微镜"),
    (re.compile(r"nanoindentation|纳米压痕", re.I), "纳米压痕仪"),
)


def instrument_topic_matches(topic: str, text: str) -> bool:
    """Recognize a previously identified instrument in a different wording."""
    normalized = " ".join(text.split())
    return topic in normalized or any(
        label == topic and pattern.search(normalized) for pattern, label in _INSTRUMENT_TOPICS
    )


@dataclass(frozen=True)
class AcademicWorkSeed:
    """One original-grounded lookup target, with its literal supporting passage."""

    kind: str
    identifier: str
    quote: str
    line: int
    institution: str
    person: str
    project_title: str = ""
    grant_program: str = ""
    award_year: str = ""
    site: str = ""
    field_code: str = ""


@dataclass(frozen=True)
class PaperGrantSeed:
    identifier: str
    quote: str
    locator: str
    line: int
    issuer_context: str = ""
    recipient_hint: str = ""


def funding_program_lookup_query(person: str, unit: str, program: str, year: str = "") -> str:
    """Build the query from the verified recipient, program and optional award year."""
    query = f'"{person}" "{unit}" "{program}" 项目'
    return f"{query} {year} 资助名单 获批" if year else query


def project_procurement_query(project: str, person: str, institution: str, stage: str) -> str:
    if stage == "title":
        return f'"{project}" "{institution}" 设备费 仪器购置 采购意向 招标 成交'
    if stage == "team":
        return f'"{person}" "{institution}" 使用单位 项目负责人 设备采购 招标 合同 验收'
    return ""


def procurement_original_leads(observations, tasks, project: str, institution: str):
    """Use a topical, titled procurement reference to look for its official issuer."""
    searches = {task.task_id for task in tasks if (proof := task.params.get("evidence_followup") or {})
                and proof.get("kind") == "project_procurement" and proof.get("identifier") == project}
    if not searches or not institution:
        return ()
    terms = set(re.findall(r"(?=([\u4e00-\u9fff]{2}))", project))
    terms -= {"材料", "项目", "研究", "科技", "功能", "开发", "新型", "设计", "平台", "调控", "制备", "设备", "技术"}
    if not terms:
        return ()
    references = {}
    for observation in observations:
        if observation.task_id not in searches:
            continue
        for hit in observation.actual_params.get("relevance_rejected", ()):
            if hit.get("reason") not in {"academic_work_publisher_not_official", "academic_work_anchor_unconfirmed"}:
                continue
            heading = re.split(r"\s+-\s+|(?<=公告)-|(?<=合同)-|(?<=意向)-|(?<=结果)-|[—–_|｜]",
                               str(hit.get("title") or ""), maxsplit=1)[0].strip()
            if not institution_mentioned(institution, heading) or not 16 <= len(heading) <= 110:
                continue
            target = heading.replace(institution, "", 1)
            if (re.search(r"采购(?:项目|合同|公告|意向)|招标(?:公告|结果)|(?:中标|成交|验收)公告", target)
                    and terms.intersection(re.findall(r"(?=([\u4e00-\u9fff]{2}))", target))):
                references.setdefault(heading, observation.observation_id)
    return tuple(references.items())


def academic_funding_programs(
    document: DocumentVersion, original: str, *, entity: Entity, opportunity: Opportunity,
    config: Config, cutoff: str,
) -> tuple[AcademicWorkSeed, ...]:
    """A named funding program is a lookup anchor even when the project title is still missing."""
    from ..evidence.academic_originals import (
        academic_profile_has_subject, academic_snapshot_available, university_original_matches,
    )

    unit, name = (entity.primary_unit if entity else ""), (entity.canonical_name if entity else "")
    if (not unit or not name or not opportunity or opportunity.track is not Track.ACADEMIC
            or document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or (document.publish_date and document.publish_date > cutoff)
            or not (campus_root(document.url, config.policy)
                    or (util.official_cn_domain_rank(document.url) == 0 and config.policy.domain_allowed(document.url)))):
        return ()
    result = {}
    if (academic_snapshot_available(document, cutoff)
            and academic_profile_has_subject(document, original, entity)
            and university_original_matches(document, original, entity, config)):
        for line_number, line in enumerate(original.splitlines(), 1):
            quote = line.strip()
            label, _, value = util.nfkc(quote).partition(":")
            fields = re.split(r"[、,]", value) if label == "专家类别" else (util.nfkc(quote),)
            for field in fields:
                match = _PROFILE_GRANT_AWARD.fullmatch(field.strip())
                if not match:
                    continue
                program, year = match["program"], match["year"] or ""
                if year > cutoff[:4]:
                    continue
                existing = result.get(program)
                if existing is None or year > existing.award_year:
                    result[program] = AcademicWorkSeed(
                        "named_funding_program", program, quote, line_number, unit, name,
                        grant_program=program, award_year=year,
                    )
    if not document.publish_date:
        return tuple(result.values())
    for line_number, line in enumerate(original.splitlines(), 1):
        if name not in line or not institution_mentioned(unit, line):
            continue
        bio = re.match(rf"\s*{re.escape(name)}\s*[,，：:]\s*{re.escape(unit)}", line)
        for clause in re.split(r"[。！？；;]", line):
            quote = clause.strip()
            role = r"(?:主持|牵头|负责人|获批|获资助)"
            timing = r"(?:目前|现|正|在|曾|已|先后|主要)*"
            explicit = re.search(rf"{re.escape(name)}(?:教授|研究员|院士|团队)?\s*{timing}{role}", quote)
            bio_role = bio and re.match(rf"{timing}{role}", quote)
            if (not (explicit or bio_role) or re.search(r"未获|尚未获|拟申报|将申报", quote)):
                continue
            if explicit:
                quote = quote[explicit.start():]
            for match in _NAMED_FUNDING_PROGRAM.finditer(quote):
                program = re.sub(r"^(?:国家自然科学基金(?:委)?\s*)", "", match[0]).removesuffix("项目")
                result.setdefault(program, AcademicWorkSeed("named_funding_program", program, quote,
                                                           line_number, unit, name, grant_program=program))
    return tuple(result.values())


def _award_tokens(value: str):
    """Rejoin line-wrapped codes within a funding field, never across prose."""
    joined = re.sub(r"(?<=[\d-])[ \t]*\r?\n[ \t]*(?=\d)", "", util.nfkc(value))
    joined = re.sub(r"(?<=\d)\s*and\s*(?=\d)", ",", joined, flags=re.I)
    for segment in re.split(r"[,;、]|\band\b|及|和", joined, flags=re.I):
        segment = re.split(r"\s+to\s+", segment, maxsplit=1, flags=re.I)[0]
        token = re.sub(r"^\s*(?:Nos?\.?|编号|项目号|批准号)\s*[:：#]?\s*(?=\d)", "", segment,
                       flags=re.I).strip().strip(".。)")
        if not _AWARD_TOKEN.fullmatch(token) or not any(char.isdigit() for char in token):
            continue
        if token.isdigit() and len(token) < 6:
            continue
        if re.fullmatch(r"(?:19|20)\d{2}[-/.]\d{1,2}(?:[-/.]\d{1,2})?", token):
            continue
        yield token


def _compact_funding_field(value: str) -> str:
    joined = re.sub(r"(?<=[A-Za-z])[-\u00ad][ \t]*\r?\n[ \t]*(?=[A-Za-z])", "", value)
    return util.norm_for_match(joined)


def paper_funding_seeds(document: DocumentVersion, original: str) -> tuple[PaperGrantSeed, ...]:
    """Recover exact literature funding codes without assigning a recipient or PI."""
    if document.doc_type is not DocType.PAPER:
        return ()
    if document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT):
        return _indexed_paper_funding(document, original)
    seeds: dict[str, PaperGrantSeed] = {}
    for heading in _FUNDING_HEADING.finditer(original):
        start = heading.end()
        end = min(len(original), start + 1600)
        if section := _NEXT_SECTION.search(original, start, end):
            end = section.start()
        text = original[start:end]
        has_funding_context = (not heading["head"].casefold().startswith("acknowledg") and heading["head"] != "致谢"
                               or bool(_SUPPORT.search(_compact_funding_field(text[:450]))))
        groups = [(match.start(), match.end(), match[1])
                  for match in re.finditer(r"[（(]([^()（）]{4,230})[）)]", text)
                  if has_funding_context and _AWARD_CONTEXT.search(_compact_funding_field(
                      _FUNDING_CLAUSE_BOUNDARY.split(text[max(0, match.start() - 160):match.start()])[-1]))]
        for label in _AWARD_LABEL.finditer(text):
            if field := re.match(r"[ \t:：#]*([a-z0-9][a-z0-9_./-]{3,39})", text[label.end():], re.I):
                groups.append((label.start(), label.end() + field.end(), field[1]))
        for begin, finish, value in sorted(groups):
            quote = (text if len(text.strip()) <= 450 else text[max(0, begin - 80):finish]).strip()
            if len(quote) > 450:
                continue
            line = original.count("\n", 0, start + begin) + 1
            page = next((index for index, (left, right) in enumerate(
                (document.identifiers or {}).get("pdf_page_ranges", ()), start=1)
                if left <= start + begin < right), None)
            locator = f"PDF 第 {page} 页 · {heading['head']}" if page else f"{heading['head']} · 第 {line} 行"
            # A single line break can come from PDF layout, including inside an issuer name.
            # Work on local context only so a previous grant never supplies this award's issuer.
            issuer_context = _FUNDING_CLAUSE_BOUNDARY.split(text[max(0, begin - 160):begin])[-1].strip()
            for code in _award_tokens(value):
                recipient = re.search(rf"(?<![\w./-]){re.escape(code)}\s+to\s+([^,;()，；]+)", value, re.I)
                seed = PaperGrantSeed(code, quote, locator, line, issuer_context,
                                     recipient[1].strip() if recipient else "")
                prior = seeds.get(code.casefold())
                if prior is None or (seed.recipient_hint and not prior.recipient_hint):
                    seeds[code.casefold()] = seed
    return tuple(seeds.values())


def _indexed_paper_funding(document: DocumentVersion, original: str) -> tuple[PaperGrantSeed, ...]:
    provider = {"S03": "OpenAlex", "S04": "Crossref"}.get(document.source_id)
    if not provider or document.access_level not in {
        AccessLevel.INDEX, AccessLevel.ABSTRACT, AccessLevel.METADATA,
    }:
        return ()
    fields = (document.identifiers or {}).get(INDEX_FUNDING_RECORDS)
    if not isinstance(fields, (tuple, list)):
        return ()
    lines = {line.strip(): number for number, line in enumerate(original.splitlines(), 1)}
    records = index_funding_records((entry.get("funder"), entry.get("identifier"))
                                    for entry in fields if isinstance(entry, Mapping))
    seeds = {}
    for record in records:
        quote = index_funding_line(record)
        if line := lines.get(quote):
            reference = record["identifier"]
            seeds.setdefault(reference.casefold(), PaperGrantSeed(
                reference, quote, f"{provider} 资助字段 · 第 {line} 行", line, record["funder"],
            ))
    return tuple(seeds.values())


def profile_funding_seeds(document: DocumentVersion, original: str, *, entity: Entity,
                          config: Config, cutoff: str) -> tuple[PaperGrantSeed, ...]:
    """Recover project numbers from the target's own profile section for lookup only."""
    from ..evidence.academic_originals import academic_profile_has_subject

    if (not entity.primary_unit or document.doc_type not in {DocType.NEWS, DocType.OTHER, DocType.PROJECT_RECORD}
            or document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or (document.publish_date and document.publish_date > cutoff)
            or not campus_root(document.url, config.policy)
            or not publisher_matches(entity.primary_unit, document.title, original, document.publisher)):
        return ()
    names = {util.norm_for_match(name).casefold() for name in (entity.canonical_name, *entity.aliases) if name}
    lines = original.splitlines()
    named_profile = (document.doc_type in {DocType.NEWS, DocType.OTHER}
                     and academic_profile_has_subject(document, original, entity))
    sections = enumerate(lines[:180] if named_profile else lines[:65], start=1)
    stop = (r"\s*(?:其他成员|团队成员)\s*[:：]?" if named_profile else
            r"\s*(?:其他成员|团队成员|通讯地址|联系方式|邮箱|电子邮件)\s*[:：]?")
    for heading_line, line in sections:
        if _profile_project_heading(line):
            break
        if re.match(stop, line):
            return ()
    else:
        return ()
    head = lines[:heading_line - 1] if named_profile else lines[:min(6, heading_line - 1)]
    labels = (*re.split(r"[-—–_|｜·]", document.title), *head)
    if not names.intersection(util.norm_for_match(label).casefold() for label in labels):
        return ()

    seeds: dict[str, PaperGrantSeed] = {}
    for line_number, line in sections:
        line = line.strip()
        if not line:
            continue
        normalized = util.nfkc(line)
        if (_profile_project_heading(normalized) or re.match(
                r"(?:通讯地址|联系方式|邮箱|电子邮件|团队成员|其他成员|代表性(?:论文|成果)|主要(?:论文|成果))",
                normalized)):
            break
        if (len(normalized) > 300 or not re.search(r"基金|专项|计划|项目|课题", normalized)
                or not re.search(r"主持|负责人|牵头", normalized)
                or re.search(r"拟申报|拟立项|尚未获批|未获资助", normalized)
                or not _profile_project_owner_matches(normalized, names)):
            continue
        numbers = _PROFILE_PROJECT_NUMBER.findall(normalized)
        if len(numbers) == 1:
            number = numbers[0]
            context = normalized[:normalized.index(number)].strip(" ,:，：")
            seeds.setdefault(number.casefold(), PaperGrantSeed(
                number, line, f"项目列表 · 第 {line_number} 行", line_number, context, entity.canonical_name))
    return tuple(seeds.values())


def _profile_project_heading(line: str) -> bool:
    return bool(len(line) < 45 and _PROFILE_PROJECT_HEADING.search(line)
                and not _PROFILE_PROJECT_NUMBER.search(line))


def _profile_project_owner_matches(line: str, names: set[str]) -> bool:
    for match in _PROFILE_PROJECT_OWNER.finditer(line):
        value = next(part for part in match.groups() if part is not None)
        owners = {util.norm_for_match(_PROFILE_OWNER_TITLE.sub("", part.strip())).casefold()
                  for part in re.split(r"[、/&]|\s+and\s+", value, flags=re.I)}
        if "本人" not in owners and not names.intersection(owners):
            return False
    return True


def grant_lead_priority(seed: PaperGrantSeed, document: DocumentVersion, entity: Entity) -> int:
    """Order lookup hints only. The funding issuer still decides project attribution."""
    hint = util.norm_for_match(seed.recipient_hint).casefold()
    if not hint or re.search(r"\band\b|[&、]", seed.recipient_hint, re.I):
        return 1
    names = {util.norm_for_match(name).casefold() for name in (entity.canonical_name, *entity.aliases) if name}
    if hint in names:
        return 0
    if not re.fullmatch(r"(?:[A-Za-z]\.\s*){2,4}", seed.recipient_hint):
        return 1
    initials = re.sub(r"[^a-z]", "", seed.recipient_hint.casefold())
    matches = set()
    for row in (document.identifiers or {}).get("paper_authorships", ()):
        name = row.get("name", "")
        parts = re.findall(r"[a-z]+", name.casefold())
        if len(parts) >= 2 and "".join(part[0] for part in parts) == initials:
            matches.add(util.norm_for_match(name).casefold())
    if len(matches) == 1:
        return 0 if matches & names else 2
    return 1


@dataclass(frozen=True)
class PaperReferenceSeed:
    title: str
    doi: str
    quote: str
    line: int


def paper_reference_seeds(document: DocumentVersion, original: str) -> tuple[PaperReferenceSeed, ...]:
    """Find one-hop references by paper authors; each still needs independent attribution."""
    if document.doc_type != DocType.PAPER or document.access_level.rank < AccessLevel.ARTICLE_TEXT.rank:
        return ()
    authors = (document.identifiers or {}).get("paper_authorships", ())
    surnames = set()
    for row in authors:
        name = str(row.get("name") or "").strip()
        if name:
            surnames.add((name.split(",", 1)[0] if "," in name else name.split()[-1]).casefold())
    if not surnames:
        return ()
    heading = re.search(r"(?im)^\s*(?:references|bibliography|参考文献)[ \t]*[:：]?[ \t]*$", original)
    if not heading:
        return ()
    section = original[heading.end():]
    if end := _NEXT_SECTION.search(section):
        # _NEXT_SECTION recognizes funding, author contributions and other back matter.
        section = section[:end.start()]
    entries = list(re.finditer(r"(?m)^[ \t]*\[?(\d{1,3})[.\]][ \t]+", section))
    ranked = []
    for index, entry in enumerate(entries):
        end_at = entries[index + 1].start() if index + 1 < len(entries) else min(len(section), entry.end() + 450)
        quote = section[entry.start():end_at].strip()
        lead = re.match(r"([\w’-]+),[^\n]{0,90}?\bet\s*al\s*\.?\s*[,.;]?\s*(.+)", section[entry.end():end_at], re.I | re.S)
        if not lead or lead[1].casefold() not in surnames:
            continue
        match = re.search(r"(?i)\b10\.\d{4,9}/[-._;()/:a-z0-9]+", quote)
        doi = match[0].rstrip(".,;)").casefold() if match else ""
        title = re.split(r"\.(?:\s*\n|\s*[A-Z0-9]|\s*in\b)", lead[2], maxsplit=1)[0]
        title = util.norm_text(title).rstrip(".")
        if not (24 <= len(title) <= 240) or len(quote) > 600:
            continue
        line = original.count("\n", 0, heading.end() + entry.start()) + 1
        ranked.append((lead[1].casefold(), int(entry[1]), PaperReferenceSeed(title, doi, quote, line)))
    first = next(iter(authors), {}).get("name", "")
    first_surname = (first.split(",", 1)[0] if "," in first else first.rsplit(" ", 1)[-1]).casefold()
    return tuple(seed for _, _, seed in sorted(ranked, key=lambda row: (row[0] != first_surname, row[1])))


# Query vocabulary translates only words actually found in the input or an original.
_MATERIAL_TOPICS = {
    "quantum materials thin films": r"量子材料薄膜|拓扑薄膜|(?:topological|quantum)[^.\n]{0,42}\bthin films?\b",
    "quantum materials": r"量子材料|拓扑量子材料|\b(?:quantum materials|topological insulators?|quantum spin Hall)\b",
    "zeolite": r"分子筛|沸石|\bzeolites?\b|\bmolecular sieves?\b",
    "carbon nanotube": r"碳纳米管|\bcarbon nanotubes?\b",
    "heterogeneous catalysis": r"多相催化|串联催化|\b(?:heterogeneous|tandem) catalysis\b",
    "fluidized bed": r"流化床|流态化|\bfluidiz(?:ed|ation)\b",
    "solid electrolyte": r"固态电解质|\bsolid electrolytes?\b",
    "perovskite": r"钙钛矿|\bperovskites?\b",
    "high entropy alloy": r"高熵合金|\bhigh[- ]entropy alloys?\b",
    "lithium battery": r"锂(?:离子)?电池|\blithium[- ]ion batter",
    "ceramic": r"陶瓷|\bceramics?\b",
    "polymer": r"高分子|聚合物|\bpolymers?\b",
    "electron microscopy": r"电镜|电子显微|\belectron microscop",
}


def academic_team_profile_query(name: str, unit: str, direction: str) -> str:
    """Build a team lookup from intake identity and a search-only specialty hint."""
    specialty = next(iter(academic_material_topics(direction)), util.clip(direction, 40))
    role = "课题组" if util.has_cjk(name + unit) else "research group"
    return " ".join(filter(None, (f'"{name}"', f'"{unit}"', specialty, role)))


def academic_material_topics(profile: str, references: Sequence[str] = ()) -> tuple[str, ...]:
    """Return bounded query terms grounded in the scholar's public material context."""
    combined = "\n".join((profile, *references))
    known = tuple(topic for topic, pattern in _MATERIAL_TOPICS.items() if re.search(pattern, combined, re.I))
    if known or not profile.strip():
        return known
    # Unknown disciplines may still provide explicit short phrases in the profile/input.
    return tuple(dict.fromkeys(part.strip() for part in re.split(r"[；;、，,\n]", profile)
                               if 2 <= len(part.strip()) <= 42))[:2]


def paper_grant_publisher(seed: PaperGrantSeed, config: Config, entity: Entity | None = None) -> str:
    """Choose a public issuer's search domain from the original's local funding clause."""
    context = _compact_funding_field(seed.issuer_context).casefold()
    sources = config.sources
    domains = set()
    if ("nationalnaturalsciencefoundationofchina" in context or "国家自然科学基金" in context
            or re.search(r"(?<![a-z])NSFC(?![a-z])", seed.issuer_context, re.I)):
        if source := sources.get("S05"):
            domains.add(util.domain_of(source.url))
    # Regional government domains cover published decisions and their science departments.
    if any(term in context for term in ("重点研发", "自然科学基金", "科技计划", "科技创新", "科技专项", "科技攻关",
                                        "researchanddevelopmentprogram", "naturalsciencefoundation",
                                        "scienceandtechnology")):
        discovery = sources.get("S29")
        regional = discovery.supports.get("grant_regional_publishers", {}) if discovery else {}
        region = ("ordos" if "ordos" in context or "鄂尔多斯" in context else
                  "inner_mongolia" if "innermongolia" in context or "内蒙古" in context else "")
        if host := regional.get(region):
            domains.add(host)
        if ("beijing" in context or "北京市" in context or "中关村" in context) and (source := sources.get("S38")):
            domains.add(util.domain_of(source.url))
    if len(domains) == 1:
        host = next(iter(domains))
        return host if host and config.policy.domain_allowed(f"https://{host}/") else ""
    if domains:
        return ""
    if not any(term in context for term in ("initiative", "researchfund", "researchprogram", "校内", "校级", "科研", "创新基金")):
        return ""
    if entity is not None and institution_mentioned(entity.primary_unit or "", seed.issuer_context):
        profile = str((entity.attrs or {}).get("profile_url") or "")
        if campus_root(profile, config.policy):
            domains.add(util.domain_of(profile))
    directory = sources.get("S33")
    for entry in directory.supports.get("directories", ()) if directory else ():
        if any(alias and util.norm_for_match(alias).casefold() in context for alias in entry.get("units", ())):
            host = util.domain_of(str(entry.get("projects") or entry.get("faculty") or ""))
            if host.endswith((".edu.cn", ".ac.cn")) and config.policy.domain_allowed(f"https://{host}/"):
                domains.add(host)
    return next(iter(domains)) if len(domains) == 1 else ""


def paper_instrument_topic(document: DocumentVersion, original: str, *,
                           expected_quote: str | None = None) -> tuple[str, str] | None:
    """Find a method for platform lookup, with a verbatim search anchor.

    Args:
        document: Metadata of the retained paper original.
        original: Archived paper text, including its original line breaks.
        expected_quote: Optional stored citation to recheck when resuming a task.

    Returns:
        A platform topic and exact quote, or None if they cannot be located.
    """
    if (document.doc_type is not DocType.PAPER
            or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)):
        return None
    observed = re.compile(
        r"(?:performed|conducted|recorded|measured|characteri[sz]ed|acquired|collected)"
        r"(?:\s+\w+){0,12}\s+(?:using|with|on|by)|(?:使用|采用)[^。]{0,40}(?:检测|测量|表征|实测)",
        re.I,
    )
    nonlocal_method = re.compile(
        r"\b(?:not|never|could|would|will|planned)\b|\bet\s+al\b|"
        r"\b(?:previous|prior) (?:study|work)\b|"
        r"拟|计划|尚未|未(?:采用|使用|进行)|既有研究|前人研究", re.I,
    )
    split_sentence = re.compile(
        r"(?<=[.!?])(?<!\bet al\.)\s+|(?<=[。！？])|\n\s*\n|^【[^\n]+】[ \t]*\n", re.I | re.M,
    )
    references = re.compile(r"(?im)^\s*(?:【正文节：)?(?:references|bibliography|参考文献)】?\s*$")
    sections = (document.identifiers or {}).get("paper_sections") or ()
    methods = [original[part["start"]:part["end"]] for part in sections
               if isinstance(part, Mapping) and part.get("role") in {"methods", "measurement"}
               and type(part.get("start")) is int and type(part.get("end")) is int
               and 0 <= part["start"] < part["end"] <= len(original)]
    for body in methods or (original,):
        if bibliography := references.search(body):
            body = body[:bibliography.start()]
        for sentence in split_sentence.split(body):
            # Match across PDF soft wraps, and keep the exact source span for verification.
            citation = sentence.strip()
            if expected_quote is not None:
                if expected_quote != citation and all(
                        expected_quote != line.strip() for line in citation.splitlines()):
                    continue
                citation = expected_quote
            normalized = " ".join(citation.split())
            if (not 20 <= len(normalized) <= 380 or not observed.search(normalized)
                    or nonlocal_method.search(normalized)):
                continue
            for pattern, topic in _INSTRUMENT_TOPICS:
                if pattern.search(normalized):
                    return topic, citation
    if (not document.title or len(document.title) > 300
            or (expected_quote is not None and expected_quote != document.title)
            or not util.find_quote(document.title, original[:2500]).found):
        return None
    return next(((topic, document.title) for pattern, topic in _INSTRUMENT_TOPICS
                 if pattern.search(document.title)), None)


def funded_research_owner(document: DocumentVersion, original: str, reference: str,
                          entity: Entity) -> str:
    """Return a same-row quote only if the official record names this scholar and unit."""
    if (not reference or (document.identifiers or {}).get("grant_followup_reference") != reference
            or entity.track is not Track.ACADEMIC or not entity.primary_unit or not entity.canonical_name):
        return ""
    names = {util.norm_for_match(name).casefold() for name in (entity.canonical_name, *entity.aliases) if name}
    unit = util.norm_for_match(entity.primary_unit).casefold()
    for row in (document.identifiers or {}).get("project_rows", ()):
        quote = str(row.get("quote") or "")
        leaders = {util.norm_for_match(name).casefold() for name in re.split(r"[、，,；;/&]+", row.get("leader", ""))}
        if (str(row.get("number") or "").casefold() == reference.casefold() and leaders & names
                and util.norm_for_match(row.get("institution", "")).casefold() == unit
                and util.citations_match_project_ref((quote,), reference)
                and util.find_quote(quote, original).found):
            return quote
    name_pattern = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    # Outside tables keep all three fields within one clause so adjacent grant rows cannot cross-bind.
    for line in original.splitlines():
        for clause in _SENTENCE.finditer(line):
            quote = clause[0].strip()
            compact = util.norm_for_match(quote).casefold()
            if (len(quote) <= 450 and unit in compact and util.citations_match_project_ref((quote,), reference)
                    and re.search(rf"(?:项目负责人|课题负责人|负责人|主持人)[为是:：]?(?:{name_pattern})(?![a-z\u3400-\u9fff])"
                                  rf"|(?:{name_pattern})(?:教授|研究员)?(?:主持|负责|牵头)", compact)):
                return quote
    return ""


def verified_faculty_campuses(observations, documents, read_text, *, entity: Entity,
                              config: Config, cutoff: str) -> dict[str, str]:
    """Carry a campus proof across documents only after its faculty original was read."""
    from ..evidence.academic_originals import academic_profile_has_subject, university_original_matches

    unit, person = entity.primary_unit, util.norm_for_match(entity.canonical_name)
    if not unit or not person:
        return {}
    directory_hits = {util.url_key(item.url) for obs in observations for item in obs.items
                      if item.source_id == "S33" and item.identifiers.get("discovery_route") == "official_faculty_directory"
                      and publisher_matches(unit, item.title, publisher=item.publisher)
                      and person in util.norm_for_match(item.title)}
    roots = {}
    for doc_id in dict.fromkeys(doc_id for obs in observations if obs.tool == "read_document"
                               for doc_id in obs.document_ids):
        doc = documents.get(doc_id)
        if (not doc or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
                or (doc.publish_date and doc.publish_date > cutoff)
                or not (root := campus_root(doc.url, config.policy))):
            continue
        from_directory = doc.source_id == "S33" and util.url_key(doc.url) in directory_hits
        original = read_text(doc_id) or ""
        if (academic_profile_has_subject(doc, original, entity)
                and (from_directory or university_original_matches(doc, original, entity, config))):
            roots.setdefault(root, doc_id)
    return roots


def grant_campus_entry_url(url: str, policy) -> str:
    """Try HTTPS for the same archived public campus URL, without changing its path."""
    try:
        parts = urlsplit(url)
        if (parts.scheme == "http" and parts.hostname and parts.port in (None, 80)
                and not parts.username and not parts.password and policy.domain_allowed(url)):
            url = parts._replace(scheme="https", netloc=parts.hostname).geturl()
    except ValueError:
        return ""
    return url if campus_root(url, policy) else ""


def faculty_candidate_roots(items: Iterable[ObservationItem], entity: Entity, config: Config) -> set[str]:
    """Identify official campus entry points from publisher labels, not a person's name."""
    policy = config.policy
    roots = {root for item in items if item.source_id in {"S29", "S33"}
             and (root := faculty_candidate_campus(
                 entity.primary_unit or "", grant_campus_entry_url(item.url, policy), item.title,
                 item.publisher, policy, directory_verified=item.source_id == "S33"))}
    profile_url = str((entity.attrs or {}).get("profile_url") or "")
    if supplied := campus_root(grant_campus_entry_url(profile_url, policy), policy):
        roots.add(supplied)
    return roots


def unrelated_faculty_candidate(item: ObservationItem, entity: Entity, config: Config, roots: set[str],
                                *, identity_excerpts: Sequence[str] = ()) -> bool:
    """Skip a same-name personal page when its publisher cannot connect it to the target institution."""
    title = util.norm_for_match(item.title)
    unit = entity.primary_unit or ""
    name = util.norm_for_match(entity.canonical_name)
    if not roots or not unit or not name or name not in title or item.source_id not in {"S29", "S33"}:
        return False
    url = grant_campus_entry_url(item.url, config.policy)
    root = campus_root(url, config.policy)
    personal = re.search(r"教师主页|个人主页|中文主页|英文主页|faculty\s+profile", item.title, re.I)
    if (not root or root in roots or not personal
            or institution_mentioned(unit, f"{item.title}\n{item.publisher}\n{item.snippet}")):
        return False
    labels = [item.publisher, *re.split(r"[-–—_|｜·:：\s]+", item.title)]
    for label in labels:
        school = re.match(r"[\u3400-\u9fff]{2,24}?(?:大学|学院|研究院|研究所)", label)
        if not school:
            continue
        appointment = re.compile(rf"{re.escape(school[0])}[^,，。；;:：]{{0,45}}(?:教授|研究员|主任|院长|所长)")
        if any(appointment.search(quote) and entity.canonical_name in quote
               and institution_mentioned(unit, quote) for quote in identity_excerpts):
            return False
    return True


def verified_grant_campuses(observations, documents, read_text, *, entity: Entity,
                            config: Config, cutoff: str) -> dict[str, str]:
    """Recover campus navigation from historical biographies without attributing recent activity."""
    campuses = verified_faculty_campuses(observations, documents, read_text, entity=entity, config=config, cutoff=cutoff)
    unit = entity.primary_unit
    person = util.norm_for_match(entity.canonical_name)
    if not unit or not person:
        return campuses
    for doc_id in dict.fromkeys(doc_id for obs in observations if obs.tool == "read_document"
                               for doc_id in obs.document_ids):
        doc = documents.get(doc_id)
        if (not doc or doc.doc_type is not DocType.NEWS or not doc.publish_date or doc.publish_date > cutoff
                or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
                or util.norm_for_match(re.split(r"[-–—_|｜·:：]", doc.title, maxsplit=1)[0]) != person):
            continue
        entry = grant_campus_entry_url(doc.url, config.policy)
        root = campus_root(entry, config.policy) if entry else ""
        if not root or root in campuses:
            continue
        original = read_text(doc_id) or ""
        opening = re.split(r"[。；;\n]", original[:800])[:3]
        if publisher_matches(unit, doc.title, original, doc.publisher) and any(
                institution_mentioned(unit, paragraph) and re.search(r"教授|研究员|院士|博士生导师|professor", paragraph, re.I)
                for paragraph in opening):
            campuses[root] = doc_id
    return campuses


def academic_work_seeds(document: DocumentVersion, original: str, *, entity: Entity,
                        opportunity: Opportunity, config: Config, cutoff: str | date,
                        verified_campuses=()) -> tuple[AcademicWorkSeed, ...]:
    """Find named project and field trial leads eligible for scoped follow-up."""
    published, deadline = util.parse_date(document.publish_date), util.parse_date(cutoff)
    unit = str(entity.primary_unit or opportunity.execution_unit or "").strip()
    if (opportunity.track is not Track.ACADEMIC or not unit or not published or not deadline or published > deadline
            or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or document.doc_type not in (DocType.NEWS, DocType.PROJECT_RECORD, DocType.OTHER)):
        return ()
    campus, units = _publisher_scope(document, unit, entity, config, original, verified_campuses)
    if not units:
        return ()
    names = tuple(name for name in (entity.canonical_name, *entity.aliases) if name and len(name.strip()) >= 2)
    if not names:
        return ()
    alternatives = "|".join(re.escape(name.strip()) for name in sorted(names, key=len, reverse=True))
    person = rf"(?P<person>{alternatives})"
    grant_role = re.compile(
        rf"{person}(?:教授|副教授|研究员|院士|博士|老师){{0,2}}\s*(?:主持|牵头|负责|领衔)"
        rf"|(?:项目|课题)?(?:负责人|主持人|牵头人|首席专家)\s*[:：为]\s*(?P<labelled>{alternatives})",
        re.IGNORECASE,
    )
    trial_role = re.compile(
        rf"{person}(?:教授|副教授|研究员|院士|博士|老师){{0,2}}(?:研究|科研)?团队"
        rf"\s*(?:驻矿|开展|实施|完成|进行了|承担|参与|进驻|选定)"
        rf"|(?P<active>{alternatives})"
        r"(?:教授|副教授|研究员|院士|博士|老师){0,2}\s*(?:带领|带队|率队|领衔|牵头|主持|赴现场)",
        re.IGNORECASE,
    )

    seeds: dict[tuple[str, ...], AcademicWorkSeed] = {}
    institution_keys = tuple(util.norm_for_match(name) for name in units)
    for line_number, line in enumerate(original.splitlines(), start=1):
        if not campus and not any(key in util.norm_for_match(line) for key in institution_keys):
            continue
        for clause in _SENTENCE.finditer(line):
            quote = clause[0].strip()
            if not campus and not any(key in util.norm_for_match(quote) for key in institution_keys):
                continue
            lead = _project_seed(quote, line_number, unit, grant_role)
            if lead:
                seeds.setdefault((lead.kind, util.norm_for_match(lead.identifier), lead.award_year), lead)
        for lead in _field_seeds(line, line_number, unit, trial_role):
            if not campus and not any(key in util.norm_for_match(lead.quote) for key in institution_keys):
                continue
            seeds.setdefault((lead.kind, util.norm_for_match(lead.site), lead.identifier.casefold()), lead)
    return tuple(seeds.values())


def _publisher_scope(document: DocumentVersion, unit: str, entity: Entity, config: Config,
                     original: str, verified_campuses=()) -> tuple[bool, tuple[str, ...]]:
    """Resolve the declared campus roots and the unit names a government notice must show."""
    url = document.url
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False, ()
    if (parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
            or not config.policy.domain_allowed(url)):
        return False, ()
    roots = set(verified_campuses)
    institutional_names = [unit]
    directory = config.sources.get("S33")
    for record in directory.supports.get("directories", ()) if directory else ():
        names = tuple(name for name in record.get("units", ()) if name)
        if util.norm_for_match(unit) in {util.norm_for_match(name) for name in names}:
            institutional_names.extend(names)
            roots.update(filter(None, (_campus_root(record.get(field, "")) for field in ("faculty", "projects"))))
    profile = str((entity.attrs or {}).get("profile_url") or "")
    if profile and config.policy.domain_allowed(profile):
        profile_root = _campus_root(profile)
        if profile_root:
            roots.add(profile_root)
    host = util.domain_of(url)
    institution = tuple(dict.fromkeys(institutional_names))
    if host.endswith(".gov.cn") or host == "gov.cn":
        return False, institution
    if any(host == root or host.endswith("." + root) for root in roots):
        return True, institution
    if _campus_root(url):
        # An unregistered campus can still supply a lead when its page names
        # the publisher and the quoted passage independently names the unit.
        labels = [document.publisher, re.split(r"[-—–_|｜]", document.title)[-1]]
        declared = {util.norm_for_match(label) for label in labels if label}
        approved = {util.norm_for_match(name) + suffix for name in institution
                    for suffix in _PUBLISHER_LABEL_SUFFIXES}
        if declared & approved or publisher_matches(unit, document.title, original, document.publisher):
            return False, institution
    return False, ()


def _campus_root(url: str) -> str:
    host = util.domain_of(url)
    if host.endswith((".edu.cn", ".ac.cn", ".cas.cn")):
        return ".".join(host.split(".")[-3:])
    return ""


def _project_seed(quote: str, line: int, unit: str, grant_role: re.Pattern[str]) -> AcademicWorkSeed | None:
    if len(quote) > 450 or not (role := grant_role.search(quote)) or not (funded := _FUNDING_ACTION.search(quote)):
        return None
    titles = list(_PROJECT_TITLE.finditer(quote))
    if not titles:
        return None
    # A second quotation in the same sentence often names a research direction.
    # Take the title next to the named project's role, before the funding outcome where possible.
    before_funding = [match for match in titles if match.start() < funded.start()]
    title = min(before_funding or titles, key=lambda match: abs(match.start() - role.end()))
    if abs(title.start() - role.end()) > 120:
        return None
    years = list(_YEAR.finditer(quote))
    year = min(years, key=lambda match: abs(match.start() - funded.start()))[1] if years else ""
    between_title_and_role = (quote[role.end():title.start()] if role.end() <= title.start()
                              else quote[title.end():role.start()]).lstrip(" 的")
    program = (_GRANT_PROGRAM.search(quote, funded.start()) or _GRANT_PROGRAM.search(between_title_and_role)
               or _GRANT_PROGRAM.search(quote))
    project = (title[1] or title[2]).strip()
    return AcademicWorkSeed("official_project", project, quote, line, unit,
                            role["person"] or role["labelled"], project_title=project,
                            grant_program=program[0] if program else "", award_year=year)


def _field_seeds(line: str, line_number: int, unit: str, trial_role: re.Pattern[str]):
    sentences = list(_SENTENCE.finditer(line))
    for code in _FIELD_CODE.finditer(line):
        start, end = max(0, code.start() - 200), min(len(line), code.end() + 250)
        excerpt = line[start:end]
        clause = next((match for match in sentences if match.start() <= code.start() < match.end()), None)
        if clause is None or not (role := trial_role.search(line, clause.start(), clause.end())):
            continue
        activity = next((match for match in _ACTUAL_TRIAL.finditer(excerpt)
                         if not _PROSPECTIVE_TRIAL.search(excerpt[max(0, match.start() - 16):match.start()])), None)
        if activity is None:
            continue
        sites = [(match, _SITE_PREFIX.split(match[0])[-1]) for match in _SITE.finditer(excerpt)]
        candidates = [(match, name) for match, name in sites if len(name) >= 4 and match.end() <= code.start() - start]
        if not candidates:
            continue
        site_match, site_name = candidates[-1]
        # Repeated references can supply a shorter exact alias, such as a mine
        # named once with its parent company and later by its name alone.
        site = min((name for _, name in sites if len(name) >= 4 and site_name.endswith(name)), key=len)
        begin = min(start + site_match.start(), role.start(), start + activity.start())
        finish = max(code.end(), role.end(), start + activity.end())
        relevant = [match for match in sentences if match.end() > begin and match.start() < finish]
        quote = line[relevant[0].start():relevant[-1].end()].strip()
        if len(quote) > 480:
            continue
        yield AcademicWorkSeed("field_trial", code[1], quote, line_number, unit, role["person"] or role["active"],
                               site=site, field_code=code[1])
