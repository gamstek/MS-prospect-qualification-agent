"""Rank public paper leads by the experimental task that their available text can illuminate."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import TypedDict

from . import util
from .config import Config
from .domain import (
    AccessLevel, CitationExcerpt, ClaimProposal, Dimension, DocType, DocumentVersion,
    Entity, ObservationItem, Opportunity, ToolObservation, Track,
)


_SAMPLE = re.compile(r"薄膜|单晶|样品|试样|制备|外延|\b(?:thin films?|single crystals?|specimens?|samples?|"
                     r"epitax\w+|grown|fabricat\w+|synthesi[sz]\w+)\b", re.I)
_METHOD = re.compile(r"衍射|拉曼|外延|显微|输运测量|\b(?:x-?ray diffraction|XRD|GIWAXS|Raman|AFM|XPS|"
                     r"ARPES|(?:scanning |transmission )?electron microscop\w+|atomic force microscop\w+|"
                     r"scanning tunneling microscop\w+|molecular beam epitaxy|"
                     r"photoemission|spectroscop\w+|transport measurements?)\b", re.I)
_OBSERVATION = re.compile(r"实测|实验测量|实验观察|观察到|测得|\b(?:measured|observed|experimentally observed|"
                          r"we measure|measurements (?:show|reveal)|we grew|we synthesized|we fabricated)\b", re.I)
_THEORY = re.compile(r"理论预测|第一性原理|数值模拟|\b(?:we propose|we predict|theoretically predict|"
                     r"first[- ]principles calculations?|first[- ]principles computations?|effective model|"
                     r"numerical simulations?|density functional theory|symmetry analysis)\b", re.I)
_EXP_LEAD = re.compile(r"\b(?:femtosecond excit\w+|experimental evidence)\b|实验迹象", re.I)
_METHOD_LEAD = re.compile(
    r"\b(?:cyclic voltammetry|galvanostatic (?:charge|cycling)|electrochemical impedance|"
    r"thermogravimetric analysis|differential scanning calorimetry|nanoindentation|"
    r"(?:SEM|TEM|HRTEM|STEM|EDS|EDX) (?:images?|micrographs?|analysis|mapping))\b"
    r"|循环伏安|恒流充放电|电化学阻抗|热重分析|差示扫描量热|纳米压痕", re.I,
)
_FORMULA = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][a-z]?\d*){2,8}(?![A-Za-z0-9])")
_PREPARATION = re.compile(r"制备|外延|\b(?:epitaxial growth|were (?:prepared|synthesi[sz]ed|grown)|film preparation|deposition)\b", re.I)
_TEST_SITE = re.compile(r"(?:在.{2,60}(?:测量|表征)|协助.*(?:测试|表征))|\b(?:data were obtained at|tests? were conducted at|"
                        r"measurements? were (?:conducted|performed) at|assistance with)\b", re.I)
_ROLE = re.compile(r"负责|指导|完成|\b(?:responsible for|carried out|conducted the|guided and managed)\b", re.I)
_REFERENCE_TOOLTIP = re.compile(r'\[(\d+)\]\(https?://[^\s)]+#ref-[^\s)]+\s+"[\s\S]*?"\)')
_AFM_TEXT = re.compile(r"atomic force microscop|\bAFM\b|原子力显微", re.I)
_ABSTRACT_HEADING = re.compile(r"(?im)^\s*(?:摘要|abstract)\s*[:：]\s*")
PAPER_NEED_LEAD = "paper_need"
COOPERATIVE_PAPER_TASK_REASON = "PAPER_COOPERATIVE_TASK"


def is_indexed_paper(document) -> bool:
    return (document.doc_type == DocType.PAPER
            and document.access_level in {AccessLevel.INDEX, AccessLevel.METADATA, AccessLevel.ABSTRACT})


def is_literature_review(item) -> bool:
    return str((item.identifiers or {}).get("type") or "").casefold() == "review"


def topic_only_abstract(document) -> bool:
    return bool((getattr(document, "identifiers", None) or {}).get("academic_need_topic"))


def paper_need_quote(document, text: str, quote: str, value: str) -> bool:
    """Check a reproducible need signal from the saved paper or its abstract."""
    if (document.doc_type != DocType.PAPER
            or document.access_level not in {AccessLevel.ABSTRACT, AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or not isinstance(quote, str) or not isinstance(value, str)
            or not 10 <= len(quote) <= 450 or not 2 <= len(value) <= 90
            or value not in quote or util.contains_pii(quote)):
        return False
    if document.access_level != AccessLevel.ABSTRACT:
        return quote in text
    heading = _ABSTRACT_HEADING.search(text)
    return heading is not None and quote in text[heading.end():]


def paper_abstract(item) -> str:
    return str((item.identifiers or {}).get("abstract_text") or item.snippet or "")


def paper_task_signals(item) -> tuple[str, ...]:
    """Return retrieval hints, never evidence of a lab asset or an actual role."""
    if item.doc_type != DocType.PAPER or is_literature_review(item):
        return ()
    corpus = f"{item.title}\n{paper_abstract(item)}"
    experimental_lead = bool(_EXP_LEAD.search(corpus)
                             or (re.search(r"\bevidence of\b", item.title, re.I) and paper_task_material(item)))
    if _THEORY.search(corpus) and not (_OBSERVATION.search(corpus) or _METHOD.search(corpus) or experimental_lead):
        return ()
    signals = tuple(label for label, pattern in (
        ("样品与制备", _SAMPLE), ("测量与表征", _METHOD), ("实验结果", _OBSERVATION),
    ) if pattern.search(corpus))
    if not signals and experimental_lead:
        return ("实验线索",)
    return signals


def paper_task_material(item) -> str:
    """Use a concrete formula from the same paper instead of joining unrelated material topics."""
    for match in _FORMULA.finditer(util.nfkc(item.title)):
        if any(char.isdigit() for char in match[0]):
            return match[0]
    return ""


def paper_task_priority(item) -> int:
    signals = paper_task_signals(item)
    if "测量与表征" in signals or "实验结果" in signals:
        return 2 + int("样品与制备" in signals)
    return int(bool(signals))


def paper_recovery_priority(item: ObservationItem) -> int:
    """Rank exact original lookups without making byline position a task signal."""
    from .tools.academic_identity import author_name_keys, indexed_author_rows

    if (item.doc_type != DocType.PAPER or is_literature_review(item)
            or (item.raw or {}).get("is_retracted") is True):
        return 0
    corpus = f"{item.title}\n{paper_abstract(item)}"
    priority = paper_task_priority(item)
    if _THEORY.search(corpus):
        return priority
    if _METHOD_LEAD.search(corpus):
        return max(priority, 2)
    info = item.identifiers or {}
    if priority or item.source_id != "S03" or info.get("author_affiliation_status") != "matched":
        return priority
    names = author_name_keys(info.get("matched_author_name") or "")
    units = {
        util.norm_for_match(unit).casefold()
        for unit in (info.get("matched_institution"), *info.get("matched_institution_names", ()))
        if isinstance(unit, str) and unit.strip()
    }
    rows = indexed_author_rows(item, names, units)
    if sum(
        bool(author_name_keys(str(row.get("name") or "")) & names)
        for row in (item.raw or {}).get("authorships") or () if isinstance(row, dict)
    ) != 1:
        return 0
    return int(len(rows) == 1 and (
        rows[0].get("author_position") in ("first", "last")
        or rows[0].get("is_corresponding") is True
    ))


def paper_identity(item) -> str:
    identifiers = item.identifiers or {}
    doi = str(identifiers.get("doi") or "").strip().lower()
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi)
    return doi or util.url_key(item.url)


def paper_manual_review_rows(observations, documents, *, cutoff=None) -> list[tuple]:
    """Retain useful paper abstracts from discovery when no original methods were read."""
    originals = {document.document_id: paper_identity(document) for document in documents
                 if document.doc_type == DocType.PAPER and document.access_level in {
                     AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}}
    read = {(observation.opportunity_id, originals[document_id]) for observation in observations
            for document_id in observation.document_ids if document_id in originals}
    ranked = []
    for observation in observations:
        for item in observation.items:
            if ((getattr(item, "identifiers", None) or {}).get("author_affiliation_status") != "matched"
                    or (cutoff and item.publish_date and item.publish_date > cutoff)):
                continue
            priority = paper_task_priority(item)
            identity = paper_identity(item)
            if not priority or not identity or (observation.opportunity_id, identity) in read:
                continue
            abstract = paper_abstract(item)
            passages = re.split(r"(?<=[。！？])|(?<=[.!?])\s+", abstract)
            excerpt = max(passages, key=lambda part: (
                bool(_METHOD.search(part)), bool(_OBSERVATION.search(part)),
                bool(_EXP_LEAD.search(part)), bool(_SAMPLE.search(part))))
            ranked.append((priority, identity, observation, item, excerpt))
    rows, seen = [], set()
    for _, identity, observation, item, excerpt in sorted(ranked, key=lambda row: -row[0]):
        if (key := (observation.opportunity_id, identity)) in seen:
            continue
        seen.add(key)
        signals = paper_task_signals(item)
        checks = ("核对实验对象、样品来源、测试方法和执行方，并查测量结果是否改变下一轮参数"
                  if signals != ("样品与制备",) else "核对实际制备条件、实体样品和后续表征")
        rows.append((observation.opportunity_id, item.title, item.url, item.publish_date,
                     f"{observation.observation_id} / {item.source_id}", "、".join(signals),
                     util.clip(excerpt, 180) or "仅见题名", checks))
    return rows[:20]


def without_reference_tooltips(text: str) -> str:
    return _REFERENCE_TOOLTIP.sub(r"\1", text)


def paper_experiment_passages(original: str) -> list[tuple[str, str]]:
    """Find verbatim preparation, measurement and role excerpts within one retained paper."""
    traces = {}
    author_header = next((line.removeprefix("作者：") for line in original.splitlines() if line.startswith("作者：")), "")
    authors = {}
    for name in author_header.split("、"):
        initials = "".join(word[0].upper() for word in name.split())
        if initials:
            authors[initials] = "" if initials in authors else name
    for part in re.split(r"\n(?=【正文节：)", without_reference_tooltips(original)):
        if not (heading := re.match(r"【正文节：([^】]+)】\n", part)):
            continue
        title = heading[1]
        contributions = re.search(r"contributions?|作者贡献|作者分工", title, re.I)
        separator = r"\n+|(?<=[。！？])|(?<=[.!?])\s+"
        if contributions:
            separator = r"\n+|(?<=[。！？])|(?<![A-Z]\.)(?<=[.!?])\s+"
        sentences = [sentence.strip() for sentence in re.split(
            separator, part[heading.end():]) if sentence.strip()]
        for sentence in sentences:
            if re.search(r"prepar|growth|制备|生长", title, re.I) and _PREPARATION.search(sentence):
                specific = re.compile(r"epitaxial growth|外延生长", re.I)
                if "制备方法" not in traces or (specific.search(sentence) and not specific.search(traces["制备方法"])):
                    traces["制备方法"] = sentence
            if (re.search(r"methods?|measurement|characteri[sz]|实验|方法|表征", title, re.I)
                    and (_METHOD.search(sentence) or _AFM_TEXT.search(sentence))):
                traces.setdefault("表征方法", sentence)
            if (re.search(r"method|characteri[sz]|acknowledg|测量|表征|致谢", title, re.I)
                    and (match := _TEST_SITE.search(sentence))):
                text = sentence if len(sentence) <= 180 else sentence[max(0, match.start() - 50):]
                key = "协作方" if re.search(r"assistance|协助", sentence, re.I) else "测试地点"
                traces.setdefault(key, text)
            if contributions:
                person = ""
                if role := re.fullmatch(r"([^:：]+)[:：]\s*(.+)", sentence):
                    if author_header.split("、").count(role[1]) == 1:
                        person = role[1]
                elif re.search(r"\b(?:performed|supervised|prepared)\b", sentence) or _ROLE.search(
                    sentence
                ):
                    initial = re.match(r"^((?:[A-Z]\.){2,4}|[A-Z]{2,4})(?=\s)", sentence)
                    if initial:
                        person = authors.get(initial[1].replace(".", ""))
                if person:
                    traces.setdefault(f"作者贡献（{person}）", sentence)
    kinds = ("制备方法", "表征方法", "测试地点", "协作方")
    return [(kind, util.clip(traces[kind], 165)) for kind in kinds if kind in traces] + [
        (kind, util.clip(value, 165)) for kind, value in traces.items() if kind.startswith("作者贡献")][:2]


def describe_paper_methods(document, original: str) -> list[str]:
    """Describe concrete methods and locations in one paper's archived text."""
    passages = dict(paper_experiment_passages(original))
    preparation = passages.get("制备方法", "")
    measurement = passages.get("表征方法", "")
    site = passages.get("测试地点", "")
    collaborator = passages.get("协作方", "")
    notes = []
    if re.search(r"epitaxial growth|外延生长", preparation, re.I):
        material = paper_task_material(document)
        substrate = "在硅基底上" if re.search(r"silicon\s*(?:\(Si\)\s*)?substrat|硅基底", preparation, re.I) else ""
        context = f"这项工作研究的是 {material}。" if material else ""
        notes.append(f"{context}制备部分记录了{substrate}外延生长的步骤。")
    if _AFM_TEXT.search(measurement):
        target = "样品形貌" if re.search(r"morphology|形貌", measurement, re.I) else "样品"
        notes.append(f"论文用原子力显微镜（AFM）表征{target}。")
    elif re.search(r"\bXRD\b|X-ray diffraction|X射线衍射", measurement, re.I):
        notes.append("论文记录了样品的 X 射线衍射表征。")
    if re.search(r"\bGIWAXS\b", site, re.I) and re.search(r"Beijing Synchrotron Radiation Facility|北京同步辐射", site, re.I):
        notes.append("掠入射广角 X 射线散射数据在北京同步辐射装置取得。")
    if (re.search(r"\bXPS\b", collaborator, re.I)
            and re.search(r"Advanced Materials Experiment Center of Beijing Institute of Technology|北京理工大学先进材料实验中心", collaborator, re.I)):
        notes.append("论文致谢注明，北京理工大学先进材料实验中心协助开展 X 射线光电子能谱（XPS）分析。")
    return notes


def indexed_paper_method_fact(document, text, entity, observations):
    """Use exact DOI affiliation and an actual method excerpt for collaboration evidence."""
    from .tools.academic_institution import indexed_paper_author_matches

    ids = document.identifiers or {}
    if (document.doc_type != DocType.PAPER or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not ids.get("methods_available") or not ids.get("doi")):
        return None
    doi = paper_identity(document)
    if not any(
        item.doc_type == DocType.PAPER
        and (item.identifiers or {}).get("doi")
        and paper_identity(item) == doi
        and (item.raw or {}).get("authorships")
        and indexed_paper_author_matches(item, entity)
        for observation in observations for item in observation.items
    ):
        return None
    for part in re.split(r"\n(?=【正文节：)", text):
        if not (heading := re.match(r"【正文节：([^】]+)】\n", part)) or not re.search(
                r"characteri[sz]|measurement|methods?|表征|测量", heading[1], re.I):
            continue
        for sentence in re.split(r"\n+|(?<=[。！？])|(?<=[.!?])\s+", part[heading.end():]):
            quote = sentence.strip()
            if (not 20 <= len(quote) <= 360 or not _METHOD.search(quote)
                    or not re.search(r"\b(?:were measured|was measured|were conducted|were characterized|was performed|data were obtained)\b|实测|完成测量|测试结果", quote, re.I)):
                continue
            return ClaimProposal(
                judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION,
                fact=f"{entity.canonical_name}以{entity.primary_unit}署名的该项合作研究记录了实际样品测量。{quote}",
                quote=quote, locator=heading[1], document_id=document.document_id, source_id=document.source_id,
                applicable_unit=entity.primary_unit, fact_class="direction.partial")
    return None


_NUMBERED_BYLINE = re.compile(
    r"(?im)^\s*(?:authors?|作者)\s*[:：]\s*(.{8,390}?)\s*\n\s*(?:affiliations?|作者单位|单位)\s*[:：]",
    re.S,
)
_AFFILIATED_AUTHOR = re.compile(r"(?:^|[,;，；])\s*([^\d,;，；]+?)\s*(\d+(?:\s*[,，]\s*\d+)*)\s*[*†‡]?\s*(?=$|[,;，；])")
_DIGITAL_WORK = re.compile(
    r"imageanalysis|computationalmicroscop|digitalimage|analysispathsfromimagefeatures|automated(?:image|data)analysis|"
    r"machine[- ]?learning|数据分析流程|图像分析|数字图像|自动分析|机器学习", re.I,
)
_IMPLEMENTED_WORK = re.compile(
    r"(?:developedandimplemented|implementedand(?:ran|tested|validated)|implemented.{0,85}"
    r"(?:performed|executed|evaluated|tested))(?:.{0,105}(?:framework|workflow|software|pipeline|"
    r"computationalexperiment|algorithm|model))|实现.{0,35}(?:流程|软件|算法|框架).{0,50}(?:运行|验证|评估)", re.I,
)
_RESEARCH_ROLE = re.compile(
    r"providedscientificguidance|supervisedtheresearch|developed|implemented|performed|"
    r"coordinatedtheresearch|科学指导|主持研究|实施|完成(?:运算|分析)", re.I,
)
_CONTRIBUTION = re.compile(
    r"(?<![A-Za-z])(?P<authors>(?:[A-Z]\.){2,4}(?:(?:\s*[,、]\s*(?:and\s*)?|\s*(?:and|和)\s*)"
    r"(?:[A-Z]\.){2,4})*)[^.!?。；]{12,370}[.!?。；]",
)


def _paper_locator(document, offset, section):
    for page, span in enumerate((document.identifiers or {}).get("pdf_page_ranges") or (), 1):
        if (isinstance(span, (tuple, list)) and len(span) == 2
                and all(isinstance(point, int) for point in span) and span[0] <= offset < span[1]):
            return f"第 {page} 页 {section}"
    return section


def _indexed_author_names(document, unit_keys, names, observations, config):
    from .tools.academic_identity import author_name_keys, indexed_author_rows

    names_found, institution_aliases = set(), set()
    doi = paper_identity(document)
    for observation in observations:
        for item in observation.items:
            ids = item.identifiers or {}
            matched = author_name_keys(ids.get("matched_author_name") or "")
            institution = util.norm_for_match(ids.get("matched_institution") or "").casefold()
            if (item.doc_type != DocType.PAPER or not ids.get("doi") or paper_identity(item) != doi
                    or ids.get("author_affiliation_status") != "matched" or institution not in unit_keys
                    or not matched.intersection(names)):
                continue
            source = config.sources.get(item.source_id)
            if source is not None and source.connector == "openalex":
                aliases = {util.norm_for_match(name).casefold()
                           for name in ids.get("matched_institution_names", ())
                           if isinstance(name, str)}
                if ((item.raw or {}).get("authorships")
                        and len(indexed_author_rows(item, matched, unit_keys | aliases)) != 1):
                    continue
                names_found.update(matched)
                institution_aliases.update(aliases)
    return names_found, institution_aliases


def indexed_author_affiliation_matches(document, citations, entity, opportunity, observations, config):
    """Match the named author and their own affiliation on a retained index row."""
    from .tools.academic_identity import author_name_keys, discovery_pinyin_name

    if entity is None:
        return False
    names = set().union(*(author_name_keys(name) for name in (
        entity.canonical_name, *entity.aliases, discovery_pinyin_name(entity.canonical_name) or "")))
    unit_keys = {util.norm_for_match(unit).casefold() for unit in (
        entity.primary_unit, opportunity.execution_unit, *opportunity.unit_aliases) if unit}
    _, indexed_units = _indexed_author_names(document, unit_keys, names, observations, config)
    for citation in citations:
        for line in util.nfkc(citation.quote).splitlines():
            if not (row := re.fullmatch(r"\s*署名\s*:\s*([^|]+)\|\s*作者单位\s*:\s*(.+?)\s*", line)):
                continue
            affiliations = {util.norm_for_match(unit).casefold() for unit in row[2].split("、") if unit.strip()}
            if author_name_keys(row[1]) & names and affiliations & (unit_keys | indexed_units):
                return True
    return False


def cited_paper_affiliation_matches(
    document: DocumentVersion, citations: Sequence[CitationExcerpt], entity: Entity,
    opportunity: Opportunity, observations: Sequence[ToolObservation], config: Config,
) -> bool:
    """Require a cited author-affiliation row and corroborate aliases by exact paper identity."""
    from .tools.academic_identity import author_name_keys, discovery_pinyin_name

    direct_names = set().union(*(author_name_keys(name) for name in (
        entity.canonical_name, *entity.aliases,
    )))
    lookup_names = direct_names | author_name_keys(discovery_pinyin_name(entity.canonical_name) or "")
    unit_keys = {util.norm_for_match(unit).casefold() for unit in (
        entity.primary_unit, opportunity.execution_unit, *opportunity.unit_aliases,
    ) if unit}
    indexed_names, indexed_units = _indexed_author_names(
        document, unit_keys, lookup_names, observations, config,
    )
    for citation in citations:
        for line in util.nfkc(citation.quote).splitlines():
            row = re.fullmatch(r"\s*(?:署名机构|署名)\s*:\s*([^|]+)\|\s*(?:作者单位\s*:\s*)?(.+?)\s*", line)
            if row is None or not author_name_keys(row[1]) & (direct_names | indexed_names):
                continue
            affiliation = util.norm_for_match(row[2]).casefold()
            if any(key in affiliation for key in unit_keys | indexed_units if key):
                return True
    return False


def paper_study_attributed(
    document: DocumentVersion, citations: Sequence[CitationExcerpt], entity: Entity,
    opportunity: Opportunity, observations: Sequence[ToolObservation], config: Config,
) -> bool:
    """Bind a study to the assessment without inferring who performed a procedure."""
    from .tools.academic_identity import author_name_keys, discovery_pinyin_name

    if cited_paper_affiliation_matches(document, citations, entity, opportunity, observations, config):
        return True
    names = set().union(*(author_name_keys(name) for name in (
        entity.canonical_name, *entity.aliases, discovery_pinyin_name(entity.canonical_name) or "",
    )))
    units = {util.norm_for_match(unit).casefold() for unit in (
        entity.primary_unit, opportunity.execution_unit, *opportunity.unit_aliases,
    ) if unit}
    matched, _ = _indexed_author_names(document, units, names, observations, config)
    return bool(matched)


def joint_paper_evidence(document, text, entity, opportunity, config, *, observations=()):
    """Read low-tier research participation from linked byline, affiliation and contribution quotes."""
    from .tools.academic_identity import author_name_keys, discovery_pinyin_name

    if (not config.thresholds.get("qualification.bounded_joint_paper_digital_workflow", False)
            or entity is None or opportunity.track != Track.ACADEMIC or opportunity.opportunity_type != "research_task"
            or document.doc_type != DocType.PAPER or document.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}):
        return []
    heading = _NUMBERED_BYLINE.search(text[:5000])
    if heading is None:
        return []
    byline = heading[1].strip()
    authors = [(util.norm_text(name), set(re.findall(r"\d+", marks)))
               for name, marks in _AFFILIATED_AUTHOR.findall(byline)]
    front_text = text[heading.end():heading.end() + 1200]
    abstract = re.search(r"(?im)^[ \t]*(?:abstract|摘要)[ \t]*[:：]?[ \t]*\r?\n", front_text)
    if abstract is None:
        return []
    units = {match[1]: (match[0].strip(), heading.end() + match.start()) for match in re.finditer(
        r"(?m)^[ \t]*(\d{1,2})[ .]*[^\n]{8,260}", front_text[:abstract.start()])}
    names = set().union(*(author_name_keys(name) for name in (entity.canonical_name, *entity.aliases)))
    # A romanized spelling is used only to match an indexed author and DOI, never as sole identity evidence.
    lookup_names = names | author_name_keys(discovery_pinyin_name(entity.canonical_name) or "")
    unit_keys = {util.norm_for_match(unit).casefold() for unit in (
        opportunity.execution_unit, *opportunity.unit_aliases) if unit}
    indexed_names, indexed_aliases = _indexed_author_names(document, unit_keys, lookup_names, observations, config)
    targets = [(name, marks) for name, marks in authors if author_name_keys(name) & (names | indexed_names)]
    if len(targets) != 1:
        return []
    subject, marks = targets[0]
    affiliation = {mark for mark in marks & units.keys()
                   if any(unit in util.norm_for_match(units[mark][0]).casefold() for unit in unit_keys | indexed_aliases)}
    if not affiliation and indexed_names and "大学" in opportunity.execution_unit:
        # Older indexes retained the matched Chinese institution but omitted its aliases. Use the
        # only university affiliation of that verified author, never choose among two universities.
        universities = {mark for mark in marks & units.keys() if re.search(r"university|大学", units[mark][0], re.I)}
        if len(universities) == 1 and marks <= units.keys():
            affiliation = universities
    if len(affiliation) != 1:
        return []
    mark, = affiliation
    unit_line, unit_offset = units[mark]
    front = CitationExcerpt(byline, _paper_locator(document, heading.start(1), "作者及署名标号"))
    department = CitationExcerpt(unit_line.strip(), _paper_locator(document, unit_offset, "作者单位"))
    offset = heading.end() + abstract.end()
    description = re.split(r"(?im)^\s*(?:introduction|keywords|background|引言|关键词)\s*[:：]?\s*$",
                           text[offset:offset + 1600], maxsplit=1)[0]
    method_offset = next((start for start in range(0, len(description), 190)
                          if _DIGITAL_WORK.search(util.norm_for_match(description[start:start + 380]))), None)
    if method_offset is None:
        return []
    method = description[method_offset:method_offset + 380].strip()
    common = dict(document_id=document.document_id, source_id=document.source_id, applicable_unit=opportunity.execution_unit)
    evidence = [ClaimProposal(
        judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION, fact_class="direction.mention",
        fact=f"{entity.canonical_name}以该单位署名参与了论文所述的数字分析方法研究。",
        quote=method, locator=_paper_locator(document, offset + method_offset, "摘要"),
        additional_citations=(front, department), **common,
    )]
    section = re.search(r"(?im)^\s*(?:author contributions?|作者贡献|作者分工)\s*[:：]?\s*$", text)
    if section is None:
        return evidence
    tail = re.split(r"(?im)^\s*(?:competing interests|conflicts? of interest|acknowledg\w+|利益冲突|参考文献)\b",
                    text[section.end():section.end() + 3000], maxsplit=1)[0]
    authors_by_initials = {}
    for author, author_marks in authors:
        initials = "".join(part[0] for part in re.findall(r"[A-Z][a-z]+", author))
        if len(initials) >= 2:
            authors_by_initials.setdefault(initials, []).append((author, author_marks))
    target_quote = implemented = None
    for match in _CONTRIBUTION.finditer(tail):
        excerpt = match[0]
        for initials in re.findall(r"(?:[A-Z]\.){2,4}", match['authors']):
            people = authors_by_initials.get(initials.replace(".", ""), ())
            if len(people) != 1:
                continue
            person, affiliations = people[0]
            citation = CitationExcerpt(excerpt, _paper_locator(document, section.end() + match.start(), "作者贡献"))
            normalized = util.norm_for_match(excerpt)
            if person == subject and _RESEARCH_ROLE.search(normalized):
                target_quote = citation
            if mark in affiliations and _IMPLEMENTED_WORK.search(normalized):
                implemented = (person, citation)
    if target_quote is not None and implemented is not None:
        person, implementation = implemented
        references = (front, department) if implementation == target_quote else (target_quote, front, department)
        evidence.append(ClaimProposal(
            judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION, fact_class="automation.mention",
            fact=f"{entity.canonical_name}在论文中有明确研究分工，同署名部门的作者{person}实现并运行了该数字分析流程。范围限于这项合作研究。",
            quote=implementation.quote, locator=implementation.locator, additional_citations=references, **common,
        ))
    return evidence


def is_bound_joint_paper_digital_workflow(proposal, document, text, entity, opportunity, config, *, observations=()):
    return any(fact.judgment_key == "AUT-MENTION" and fact.fact == proposal.fact
               and fact.citations == proposal.citations for fact in
               joint_paper_evidence(document, text, entity, opportunity, config, observations=observations))


def paper_original_review_rows(observations, documents) -> list[tuple]:
    """Keep observed method leads and open questions alongside their own paper."""
    kinds = {"test_method": "实测方法", "testing_lab": "测试单位", "instrument_model": "仪器型号",
             "instrument_name": "仪器", "project_number": "项目号", "sample_prep": "制备",
             "execution_role": "作者贡献"}
    questions = {"sample": "是否有对应实体样品", "role": "谁实际执行", "actual_activity": "进行了哪项实验",
                 "turnaround": "周转、等待与重测时长", "iteration": "哪项结果影响下一轮实验参数"}
    papers = {doc.document_id: doc for doc in documents if doc.doc_type == DocType.PAPER}
    rows = []
    for observation in observations:
        reading = getattr(observation, "article_reading", None) or {}
        for document_id in dict.fromkeys(observation.document_ids):
            document = papers.get(document_id)
            if not document:
                continue
            leads = [lead for lead in reading.get("leads", ()) if lead.get("document_id") == document_id
                     and lead.get("kind") in kinds]
            if not any(lead["kind"] != "project_number" for lead in leads):
                continue
            open_questions = dict.fromkeys(questions[gap["field"]] for gap in reading.get("missing_fields", ())
                                           if gap.get("document_id") == document_id and gap.get("field") in questions)
            rows.append((observation.opportunity_id, document.title, document.url,
                         f"{document_id} / {observation.observation_id}",
                         "；".join(f'{kinds[lead["kind"]]} {lead["value"]}' for lead in leads),
                         "、".join(open_questions) or "按同批样品核对测试如何影响下一轮实验"))
    return rows[:20]


# --------------------------------------------------------------------------- #
# index funding fields (merged from tools/academic_funding.py)
# --------------------------------------------------------------------------- #
INDEX_FUNDING_RECORDS = "index_funding_records"
_AWARD_ID = re.compile(r"[A-Za-z0-9][-A-Za-z0-9/_.]{2,38}[A-Za-z0-9]")
_FUNDING_DATE = re.compile(r"(?:19|20)\d{2}[-/.]\d{1,2}(?:[-/.]\d{1,2})?")


class IndexFundingRecord(TypedDict):
    funder: str
    identifier: str


def index_funding_records(
    fields: Iterable[tuple[object, object]],
) -> list[IndexFundingRecord]:
    """Keep literal funder/identifier pairs from well-formed provider fields."""
    records: list[IndexFundingRecord] = []
    seen: set[tuple[str, str]] = set()
    for value, code in fields:
        if not isinstance(value, str) or not isinstance(code, str):
            continue
        funder = " ".join(util.norm_text(value).split())
        identifier = util.nfkc(code).strip()
        if (not funder or len(funder) > 180 or not _AWARD_ID.fullmatch(identifier)
                or not any(char.isdigit() for char in identifier)
                or _FUNDING_DATE.fullmatch(identifier)
                or (identifier.isdigit() and len(identifier) < 6)):
            continue
        key = funder.casefold(), identifier.casefold()
        if key in seen:
            continue
        records.append(IndexFundingRecord(funder=funder, identifier=identifier))
        seen.add(key)
    return records


def index_funding_line(record: IndexFundingRecord) -> str:
    """Label normalized provider fields as an index record for exact citation."""
    return f"论文索引资助方：{record['funder']} | 资助编号：{record['identifier']}"
