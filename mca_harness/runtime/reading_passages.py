"""Index continuous passages of the retained original for local rereading."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise

from .. import util
from ..domain import (
    AccessLevel,
    DocType,
    DocumentVersion,
    Entity,
    ObservationItem,
    ToolObservation,
    Track,
)
from ..tools.academic_identity import author_name_keys, discovery_pinyin_name

_HEADING = re.compile(
    r"^[ \t]*(?:【正文节[:：]([^\n】]+)】|"
    r"((?:\d+(?:\.\d+)*\.?\s+|第[一二三四五六七八九十\d]+[节章]\s*|[一二三四五六七八九十]+[、．]\s*)"
    r"[^\n]{2,100})|"
    r"(abstract|introduction|(?:materials? and )?methods?|experimental (?:methods?|section|details)|"
    r"results?(?: and discussion)?|discussion|limitations|conclusions?|references|author contributions?|"
    r"acknowledg(?:e)?ments?|funding|supplementary (?:materials?|information)|"
    r"摘要|实验方法|材料与方法|结果与讨论|作者贡献|作者分工|致谢|参考文献))"
    r"[ \t]*$", re.I | re.M,
)
_CUES = tuple(map(lambda pattern: re.compile(pattern, re.I), (
    r"方法|制样|制备|样品|样本|批次|配比|流程|method|experiment|specimen|preparation|samples?|batch",
    r"表征|测试|检验|检测|实测|谱图|测量结果|characteri[sz]ation|test|measure|spectr|results?",
    r"仪器|设备|型号|供应商|设备接口|操作方|instrument|equipment|model number|vendor",
    r"附件|补充材料|补充表|supplement|supporting information|appendix|attachment",
    r"采购|询价|招标|成交|中标|标包|合同|验收|运行|交付|采购编号|tender|procurement|commissioning",
    r"预算|资金|项目号|项目编号|立项|专项|招标编号|budget|allocation|project number",
    r"归属|执行单位|作者|承担方|外协|代测|机构|贡献|affiliation|authors?|contribution|external",
    r"局限|反证|模拟|仿真|计算|错误|限制|limitations?|simulation|computational|uncertainty",
)))

# Each row connects a question field to specific original-text signals.
# A span's signals guide reading only. They do not establish any fact.
_EVIDENCE_FIELDS = tuple(tuple(re.compile(pattern, re.I) for pattern in row) for row in (
    (r"制样|制备|制成|合成|生长|配方|prepar|synthesi[sz]|fabricat|growth",
     r"制样|制备|(?:sample|specimen|substrate|film) preparation|synthesis|fabrication|(?:crystal|film) growth",
     r"(?:样品|试样)[^。\n]{0,18}(?:制备|合成)|(?:were|was) (?:prepared|grown|synthesized|fabricated)|thin film preparation"),
    (r"表征|测量|实测|测定|characteri[sz]|measure|diffraction",
     r"表征|测量|characteri[sz]ation|measurements?|diffraction",
     r"(?:进行|采用|使用)[^。\n]{0,24}(?:表征|测量|实测)|(?:were|was) measured (?:with|using|by)|measurements?[^.\n]{0,45} (?:were|was) (?:conducted|performed)|polari[sz]ed infrared spectroscopy|characteri[sz]ed (?:by|using)"),
    (r"执行|操作方|承担|课题组|署名|合作方|归属|外协|代测|贡献|contribution|performed|operator|affiliation",
     r"作者贡献|执行单位|承担单位|author contributions?|^Contributions$|team responsibilities",
     r"(?:负责|承担|委托)[^。\n]{0,28}(?:实验|测试|制备|表征|测量)|(?:is|was|were) responsible for (?:experiments|conducting experiments|obtaining data)|(?:performed|conducted) (?:the )?experiments"),
    (r"基金|资助|致谢|项目号|立项|approved (?:grant|project)|award (?:id|number)|funding|acknowledg",
     r"基金资助|获批项目|^funding$",
     r"(?:批准号|资助编号|获批项目)|(?:国家自然科学基金|科技计划)[^。\n]{0,100}\d{5,}|financially\s*supported|grant\s*(?:id|no\.?|number)|award\s*(?:id|no\.?|number)"),
    (r"营业收入|营收|合并|母公司|财报|年度报告|研发投入|利润|revenue|income statement",
     r"合并利润表|母公司利润表|主要会计数据|income statement|financial highlights",
     r"(?:营业收入|研发投入|利润总额)[^。\n]{0,35}\d[\d,.]{3,}|(?:母公司|合并)利润表|(?:revenue|research and development expense)[^\n]{0,35}\d[\d,.]{3,}"),
    (r"母公司|单体|standalone|parent company",
     r"母公司利润表|单体报表|parent company income statement|standalone financial statements",
     r"(?:母公司|单体)(?:利润表|财务报表)[\s\S]{0,650}(?:营业收入|营业总收入)[^\n]{0,50}\d[\d,.]{3,}|(?:parent company|standalone)[^\n]{0,50}(?:revenue|net income)[^\n]{0,35}\d"),
    (r"预算|经费|金额|限价|报价|设备费|万元|cny|budget|estimated value",
     r"预算|经费|金额|限价|报价|budget|estimated value",
     r"(?:采购预算|最高限价|批准金额|直接经费|设备费|成交金额)[^。\n]{0,40}\d|(?:budget|estimated value|price ceiling)[^\n]{0,35}\d"),
    (r"采购|招标|比选|标包|窗口|中标|成交|更正|终止|验收|采购意向|procurement|tender|award notice",
     r"采购意向|招标公告|招标文件|中标|成交|更正|终止|验收|tender|procurement|award notice",
     r"(?:投标|报价|响应文件)[^。\n]{0,22}(?:截止|递交|提交)|(?:中标|成交|更正|终止|验收)(?:结果)?(?:公告|日期|公示)|(?:tender|bid|submission) deadline|contract award notice"),
    (r"项目编号|项目名称|标包|建设内容|执行单位|使用单位|采购人|起止|范围|project\s+(?:scope|id|number)|lot\s+(?:id|number)|procuring entity",
     r"项目概况|采购标的|采购需求|建设内容|项目范围|scope of (?:work|procurement)",
     r"(?:项目编号|采购编号|项目名称|标包编号|采购人|使用单位|实施地点)\s*[:：]|(?:project|lot) (?:id|number)\s*:|procuring entity\s*:"),
    (r"工作流|送样|交接|上机|排队|耗时|回传|运行记录|实际运营|workflow|turnaround|sample submission",
     r"测试流程|送样记录|上机记录|运行记录|sample submission|test procedure|workflow",
     r"(?:送样|上机|交接|结果回传|人员复核|复测)[^。\n]{0,25}(?:记录|时间|小时|台账)|(?:sample submission|turnaround time)[^\n]{0,35}\d"),
    (r"附件|补充表|补充材料|补充信息|附录|supplement|appendix|attachment",
     r"补充材料|补充信息|附件|附录|supplement|appendix|attachment",
     r"(?:附件|补充表|附录)\s*[A-Z]?\d|(?:supplementary table|appendix|attachment)\s+[A-Z]?\d"),
))

_REFERENCE_SECTION = re.compile(r"参考文献|^references$|bibliography", re.I)
_PAPER_BYLINE = re.compile(r"^(?:署名机构|署名|affiliation)\s*[:：]\s*([^|\n]+)\|[^\n]+$",
                          re.I | re.M)
_PAPER_OPERATION_HEADING = {
    "sample": re.compile(r"\b(?:preparation|fabrication|synthesis|manufactur\w*|deposition)\b|"
                         r"制样|制备|制成|合成|沉积", re.I),
    "test_method": re.compile(r"\b(?:characteri[sz]ation|microscopy|measurements?|spectroscopy|"
                              r"diffraction|mechanical testing)\b|表征|测量|测定|光谱|衍射", re.I),
    "role": re.compile(r"\b(?:author contributions?|contributor roles?|CRediT)\b|"
                       r"作者贡献|作者分工|执行单位|承担单位", re.I),
}
_PAPER_OPERATION_TEXT = {
    "sample": re.compile(r"\b(?:were|was|we)\s+(?:prepared|grown|synthesi[sz]ed|fabricated|"
                         r"deposited|cast)\b|(?:制备了|合成了|制得|制成|沉积得到)|"
                         r"(?:样品|试样|试件)[^。；\n]{0,25}(?:制备|合成|成型)", re.I),
    "test_method": re.compile(r"\b(?:were|was|we)\s+(?:characteri[sz]ed|measured|tested)\b|"
                              r"(?:microscopy|spectroscopy|diffractometry)\s+(?:was|were)\s+used|"
                              r"(?:进行|采用|使用)[^。；\n]{0,25}(?:表征|测量|实测|检测)", re.I),
    "role": re.compile(r"\b(?:performed|conducted|carried out)\s+(?:the\s+)?"
                       r"(?:experiments?|measurements?|tests?)\b|"
                       r"(?:负责|承担|委托)[^。；\n]{0,25}(?:实验|测试|制备|表征|测量)", re.I),
}
_PAPER_SUBJECT_TERM = re.compile(r"[a-z][a-z0-9-]{2,}|[\u3400-\u9fff]{2,}", re.I)
_PAPER_GENERIC_TERMS = frozenset("""
    and the for with from using used was were this that these their under after before material
    sample specimen film powder particle preparation fabrication synthesis method methodolog
    experiment experimental section protocol study result analysis characterization measurement
    microscopy spectroscopy test observed obtained micron image parameter morphology how check verify
""".split())
_PAPER_GENERIC_CJK = re.compile(r"如何|核对|确认|微观|制备|材料|表征|测试|分析|样品|试样|结果|方法|实验|测量")
_EXECUTION_REREAD_CUES = {
    "role": _PAPER_OPERATION_TEXT["role"],
    "actual_activity": re.compile(r"实际(?:测试|测量)|上机记录|送样|委托|共享平台|test(?:ing)? facility|"
                                  r"measurements? (?:at|using)|performed|instrument", re.I),
    "sample": _PAPER_OPERATION_TEXT["sample"],
    "test_method": _PAPER_OPERATION_TEXT["test_method"],
    "funding": re.compile(r"资助|获批项目|批准号|grant\s*(?:id|no\.?|number)|financially supported|"
                          r"funding|award\s*(?:id|no\.?|number)", re.I),
}
_REREAD_SECTION_CUES = {
    **_PAPER_OPERATION_HEADING,
    "funding": re.compile(r"funding|acknowledg|致谢|资助", re.I),
}
_NEWS_PHYSICAL_SAMPLE = re.compile(r"样品|试样|试件|薄膜|粉末|陶瓷|合金|晶体|电极|涂层|材料")
_NEWS_EXPERIMENT_ACTION = (
    r"制备了|制得|制成|合成了|烧结了|沉积了|实测了?|表征了|测定了|测试了|测量了|"
    r"(?:完成|开展|进行)了?[^，。；！？,;!?]{0,24}(?:制备|表征|测试|测量|实验|试验)"
)
_NEWS_NON_EXPERIMENT = re.compile(
    r"导航|栏目|上一篇|下一篇|责任编辑|计划|拟开展|尚未|未进行|没有|不涉及|仿真|数值模拟"
)
_NEWS_CLAUSE_BREAK = re.compile(r"[，。；！？,;!?\r\n]")
_NEWS_GROUP = r"课题组|研究团队|团队|实验室"
_NEWS_TITLE = r"副教授|教授|研究员|博士"
_NEWS_UNNAMED = r"该|本|其|有关|相关|联合|另一|其他|多个|各个|所属"
_NEWS_ACTED = (
    r"(?:已|实际|自主|独立|共同|成功|先后|分别|最终|首次)*"
    r"(?:(?:采用|使用|利用|通过|对)[^，。；！？,;!?]{1,28}?)?"
    rf"(?:{_NEWS_EXPERIMENT_ACTION})"
)


@dataclass(frozen=True)
class Passage:
    passage_id: str
    section: str
    start: int
    end: int
    page: int | None = None

    def reference(self, document_id: str) -> dict:
        ref = dict(document_id=document_id, passage_id=self.passage_id, section=self.section,
                   start=self.start, end=self.end)
        if self.page:
            ref["pdf_page"] = self.page
        return ref


def _sections(text: str, page_ranges: list) -> list[tuple[int, int, str, int | None]]:
    if page_ranges:
        pdf = [(span[0], span[1], f"第 {page} 页", page) for page, span in enumerate(page_ranges, 1)
               if isinstance(span, (tuple, list)) and len(span) == 2
               and all(isinstance(offset, int) for offset in span) and 0 <= span[0] < span[1] <= len(text)]
        if pdf:
            return pdf
    headings = list(_HEADING.finditer(text))
    boundaries = [(0, "页首" if headings else "正文")]
    for heading in headings:
        if heading.start() == boundaries[-1][0]:
            boundaries.pop()
        boundaries.append((heading.start(), next(label for label in heading.groups() if label).strip()[:120]))
    return [(start, end, label, None) for (start, label), (end, _) in
            zip(boundaries, [*boundaries[1:], (len(text), "")]) if end > start]


def _chunk_end(text: str, start: int, end: int, limit: int) -> int:
    boundary = min(start + limit, end)
    if boundary == end:
        return end
    floor = start + limit // 2
    # Break on a paragraph/row, then a sentence, before resorting to a fixed offset.
    for separator in ("\n", "。", ". ", " "):
        position = text.rfind(separator, floor, boundary)
        if position >= floor:
            if separator == "\n":
                table_start = position + 1
                while (next_row := text.find("\n", table_start, end)) != -1 and " | " in text[table_start:next_row]:
                    previous = text.rfind("\n", start, table_start - 1)
                    if previous == -1 or " | " not in text[previous + 1:table_start - 1]:
                        break
                    table_start = previous + 1
                if table_start < position + 1:
                    caption_start = text.rfind("\n", start, table_start - 1) + 1
                    caption = text[caption_start:table_start].strip()
                    if caption_start > start and re.match(r"(?:Table|表)\s*[A-Z]?\d", caption, re.I):
                        return caption_start
            return position + len(separator)
    return boundary


def index_passages(document_id: str, text: str, page_ranges: list, limit: int) -> list[Passage]:
    passages = []
    for start, end, section, page in _sections(text, page_ranges):
        while start < end:
            stop = _chunk_end(text, start, end, limit)
            if text[start:stop].strip():
                passages.append(Passage(f"{document_id}:{start}-{stop}", section, start, stop, page))
            start = stop
    return passages


def document_passages(document_id: str, text: str, identifiers: dict,
                      max_document_chars: int) -> list[Passage]:
    """Use the same stable passage IDs in planning and reading."""
    reserve = bool(identifiers.get("pdf_budget_pages") or identifiers.get("procurement_excerpt_ranges"))
    available = max_document_chars - (max_document_chars // 2 if reserve else 0)
    return index_passages(document_id, text, identifiers.get("pdf_page_ranges") or [],
                          max(1, min(1500, available // 3)))


def rank_passages(passages: list[Passage], text: str, question: str) -> list[Passage]:
    cues = [cue for cue in _CUES if cue.search(question)]
    words = set(re.findall(r"[a-z][a-z0-9-]{3,}|\d{3,}", question.casefold()))
    words.difference_update({"which", "what", "where", "when", "with", "article", "original", "document", "paper"})
    cjk = re.findall(r"[\u3400-\u9fff]+", question)
    terms = set(words)
    terms.update(part[index:index+3] for part in cjk for index in range(len(part)-2))

    def rank(passage: Passage) -> tuple[int, int]:
        section = passage.section.casefold()
        body = text[passage.start:passage.end].casefold()
        score = sum(9 * bool(cue.search(section)) + 3 * bool(cue.search(body)) for cue in cues)
        score += sum(6 * (term in section) + (term in body) for term in terms)
        if re.search(r"参考文献|references| bibliography", section):
            score -= 12
        return -score, passage.start

    return sorted(passages, key=rank)


def passage_body(span: Passage, text: str) -> tuple[str, int]:
    """Return original prose and its offset, skipping an indexed heading."""
    excerpt = text[span.start:span.end]
    heading = _HEADING.match(excerpt)
    offset = heading.end() if heading else 0
    return excerpt[offset:], span.start + offset


def strong_field_passages(
    baseline: Sequence[Passage], text: str, question: str,
) -> list[Passage]:
    """Retain the best original direct excerpt for each requested rule field."""
    protected = set()
    for query, _, content in _EVIDENCE_FIELDS:
        if query.search(question):
            for span in baseline:
                if (not _REFERENCE_SECTION.search(span.section)
                        and content.search(text[span.start:span.end])):
                    protected.add(span)
                    break
    return [span for span in baseline if span in protected]


def academic_news_original(document: DocumentVersion, track: Track) -> bool:
    """Limit prose handling to retained academic website text without table locators."""
    ids = document.identifiers or {}
    return (track is Track.ACADEMIC
            and document.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            and document.doc_type in {DocType.NEWS, DocType.OTHER}
            and (bool(ids.get("html_body_scope"))
                 or document.doc_type is DocType.NEWS and document.source_id in {"S29", "S33"})
            and document.locator_kind != "page"
            and not any(ids.get(key) for key in (
                "pdf_page_ranges", "pdf_budget_pages", "procurement_excerpt_ranges", "project_rows",
            )))


def _news_actor_action(entity: Entity) -> re.Pattern[str] | None:
    names = set((entity.canonical_name, entity.group_name or "", *entity.aliases))
    names = sorted({name.strip() for name in names if len(name.strip()) >= 2},
                   key=lambda name: (-len(name), name))
    if not names:
        return None
    subject = "|".join(map(re.escape, names))
    return re.compile(rf"(?:{subject})(?:{_NEWS_TITLE})?(?:的?(?:{_NEWS_GROUP}))?{_NEWS_ACTED}")


def news_task_citation_issue(quote: str, entity: Entity, *, recovered_main: bool) -> str:
    """Keep an adjacent team's operation from supporting an academic news task."""
    actor_action = _news_actor_action(entity)
    clauses = _NEWS_CLAUSE_BREAK.split(quote)
    unit = entity.primary_unit.strip()
    # An explicitly named team or titled person gives a local operator.
    prefix = rf"(?:^|{re.escape(unit)})" if unit else "^"
    named_operator = re.compile(
        rf"{prefix}\s*(?!(?:{_NEWS_UNNAMED}))[\u3400-\u9fff]{{2,4}}?"
        rf"(?:(?:{_NEWS_TITLE})(?:的?(?:{_NEWS_GROUP}))?|(?:{_NEWS_GROUP})){_NEWS_ACTED}"
    )
    for clause in clauses:
        if named_operator.search(clause) and not (actor_action and actor_action.search(clause)):
            return "subject_mismatch"
    if recovered_main and not (actor_action and any(actor_action.search(c) for c in clauses)):
        return "subject_unconfirmed"
    return ""


def select_academic_news_passages(
    ranked: list[Passage], text: str, question: str, limit: int, *,
    entity: Entity, required_prefix: int,
) -> list[Passage]:
    """Prioritize explicitly attributed experiment prose within the baseline passage count."""
    unit = entity.primary_unit.strip()
    action = _news_actor_action(entity)
    baseline = select_passages(ranked, text, question, limit, required_prefix=required_prefix)
    if action is None or not unit or not baseline:
        return baseline

    def has_attributed_experiment(span: Passage) -> bool:
        for line in text[span.start:span.end].splitlines():
            if unit not in line:
                continue
            for clause in _NEWS_CLAUSE_BREAK.split(line):
                if (_NEWS_PHYSICAL_SAMPLE.search(clause) and action.search(clause)
                        and not _NEWS_NON_EXPERIMENT.search(clause)):
                    return True
        return False

    promoted = sorted(ranked, key=lambda span: not has_attributed_experiment(span))
    if promoted == ranked:
        return baseline
    return select_passages(
        promoted, text, question, limit, required_prefix=required_prefix,
    )[:len(baseline)]


def select_passages(ranked: list[Passage], text: str, question: str, limit: int, *,
                    required_prefix: int = 1) -> list[Passage]:
    """Keep the required prefix and pair an annual-table row with its source header."""
    prior = _select_by_fields(ranked, text, question, limit, required_prefix=required_prefix)
    if not question or len(prior) <= required_prefix or len(prior) == len(ranked):
        return prior
    group = table_passages(ranked, text, question, prior)
    if not group or all(span in prior for span in group):
        return prior

    chosen = list(dict.fromkeys([*prior[:required_prefix], *group]))
    remaining = limit - sum(span.end - span.start for span in chosen)
    if remaining < 0 or len(chosen) > len(prior):
        return prior
    for span in prior:
        if len(chosen) == len(prior):
            break
        if span not in chosen and span.end - span.start <= remaining:
            chosen.append(span)
            remaining -= span.end - span.start

    # Preserve direct evidence for other fields covered by the original selection.
    for query, _, content in _EVIDENCE_FIELDS:
        if query.search(question) and any(
            span not in chosen and content.search(text[span.start:span.end]) for span in prior
        ) and not any(content.search(text[span.start:span.end]) for span in chosen):
            return prior
    return chosen


def _select_by_fields(ranked: list[Passage], text: str, question: str, limit: int, *,
                      required_prefix: int) -> list[Passage]:
    """Prefer spans that cover more requested fields within the baseline reading budget."""
    baseline = []
    remaining = limit
    for span in ranked:
        size = span.end - span.start
        if size <= remaining:
            baseline.append(span)
            remaining -= size
    fields = [(heading, content) for query, heading, content in _EVIDENCE_FIELDS if query.search(question)]
    if len(fields) < 2 or len(baseline) <= required_prefix:
        return baseline

    def signals(span: Passage) -> tuple[int, ...]:
        if _REFERENCE_SECTION.search(span.section):
            return (0,) * len(fields)
        excerpt = text[span.start:span.end]
        return tuple(2 if content.search(excerpt) else int(bool(heading.search(span.section)))
                     for heading, content in fields)

    strength = {span: signals(span) for span in ranked if span.end - span.start <= limit}
    selected = baseline[:required_prefix]
    remaining = limit - sum(span.end - span.start for span in selected)

    def coverage(spans: list[Passage]) -> tuple[int, ...]:
        return tuple(max((strength[span][index] for span in spans), default=0) for index in range(len(fields)))

    used = set(selected)
    covered = coverage(selected)
    for _ in range(len(selected), len(baseline)):
        available = [span for span in ranked if span not in used and span.end - span.start <= remaining]
        if not available:
            break

        def gain(span: Passage) -> tuple[int, int, int]:
            updates = tuple(zip(covered, strength[span]))
            direct = sum(old < 2 and new == 2 for old, new in updates)
            headings = sum(not old and bool(new) for old, new in updates)
            return direct, headings, -(span.end - span.start) if direct or headings else 0

        chosen = max(available, key=gain)
        selected.append(chosen)
        used.add(chosen)
        covered = tuple(max(old, new) for old, new in zip(covered, strength[chosen]))
        remaining -= chosen.end - chosen.start

    before = coverage(baseline)
    if sum(value == 2 for value in covered) > sum(value == 2 for value in before) and all(
            new == 2 or old < 2 for old, new in zip(before, covered)):
        return selected
    return baseline


def paper_attribution_passage(ranked: Sequence[Passage], text: str,
                              author_names: Sequence[str]) -> Passage | None:
    """Locate an explicit same-row byline for the requested author within the original."""
    if not author_names:
        return None
    lookup = (*author_names, discovery_pinyin_name(author_names[0]) or "")
    names = set().union(*(author_name_keys(name) for name in lookup))
    for passage in ranked:
        if any(author_name_keys(row[1]) & names
               for row in _PAPER_BYLINE.finditer(text[passage.start:passage.end])):
            return passage
    return None


def _paper_subject_terms(value: str) -> set[str]:
    terms = set()
    for token in _PAPER_SUBJECT_TERM.findall(value.casefold()):
        if re.fullmatch(r"[\u3400-\u9fff]+", token):
            token = _PAPER_GENERIC_CJK.sub(" ", token)
            terms.update(part for part in token.split() if len(part) >= 2)
        else:
            word = token[:-1] if token.endswith("s") and not token.endswith("ss") else token
            if word not in _PAPER_GENERIC_TERMS:
                terms.add(word)
    return terms


def _paper_method_pair(ranked: Sequence[Passage], text: str, question: str,
                       limit: int) -> tuple[Passage, ...]:
    sample_query, measure_query = (field[0] for field in _EVIDENCE_FIELDS[:2])
    if not (sample_query.search(question) and measure_query.search(question)):
        return ()
    query_terms = _paper_subject_terms(question)
    methods = {"sample": [], "test_method": []}
    for rank, span in enumerate(ranked):
        if span.end - span.start >= limit or _REFERENCE_SECTION.search(span.section):
            continue
        heading = span.section.rsplit(" / ", 1)[-1]
        body = text[span.start:span.end]
        for field in methods:
            if (_PAPER_OPERATION_HEADING[field].search(heading)
                    and _PAPER_OPERATION_TEXT[field].search(body)):
                methods[field].append((rank, span, _paper_subject_terms(heading),
                                       _paper_subject_terms(body[:600])))

    def pair_score(prep, test) -> tuple[int, ...]:
        prep_rank, prep_span, prep_heading, prep_body = prep
        test_rank, test_span, test_heading, test_body = test
        shared_heading = prep_heading & test_heading
        shared_subject = prep_heading & test_body | test_heading & prep_body
        return (len((shared_heading | shared_subject) & query_terms),
                len(shared_heading), len(shared_subject),
                -abs(prep_span.end - test_span.start), -prep_rank - test_rank)

    pairs = ((prep, test) for prep in methods["sample"][:16] for test in methods["test_method"][:16]
             if prep[1] != test[1]
             and prep[1].end - prep[1].start + test[1].end - test[1].start <= limit
             and (prep[2] & test[2] or prep[2] & test[3] or test[2] & prep[3]))
    best = max(pairs, key=lambda pair: pair_score(*pair), default=None)
    return (best[0][1], best[1][1]) if best else ()


def select_paper_passages(ranked: list[Passage], text: str, question: str, limit: int, *,
                          author_names: Sequence[str] = (), preferred: Sequence[str] = (),
                          required_prefix: int = 1) -> list[Passage]:
    """Pack related operations and attribution under the existing per-document limit.

    Args:
        ranked: Original spans ordered by ordinary question relevance.
        text: Retained source containing the original offsets for those spans.
        question: Active evidence gap and paper-card fields.
        limit: Maximum original characters to present.
        author_names: Target name and its known aliases, for passage selection only.
        preferred: Previously inspected original passage IDs ordered by review relevance.
        required_prefix: Legacy minimum rank prefix outside focused paper grouping.

    Returns:
        Source spans in reading priority order with unchanged IDs and offsets.
    """
    selected = []
    remaining = limit

    def take(span: Passage | None) -> None:
        nonlocal remaining
        if span is not None and span not in selected and span.end - span.start <= remaining:
            selected.append(span)
            remaining -= span.end - span.start

    byline = paper_attribution_passage(ranked, text, author_names)
    if any(field[0].search(question) for field in _EVIDENCE_FIELDS[:3]):
        take(byline)
    if preferred:
        take(byline)
        by_id = {span.passage_id: span for span in ranked}
        prior = [by_id[ref] for ref in dict.fromkeys(preferred)
                 if ref in by_id and by_id[ref] != byline]
        for span in prior[:2]:
            take(span)
    room = remaining - (byline.end - byline.start if byline and byline not in selected else 0)
    pair = _paper_method_pair([span for span in ranked if span not in selected], text, question, room)
    if pair:
        take(byline)
        for span in pair:
            take(span)
        if _EVIDENCE_FIELDS[2][0].search(question):
            take(next((span for span in ranked
                       if _PAPER_OPERATION_HEADING["role"].search(span.section)
                       and (span.end - span.start <= remaining)), None))
    if not selected:
        return _select_by_fields(ranked, text, question, limit, required_prefix=required_prefix)
    tail = [span for span in ranked if span not in selected]
    return [*selected, *_select_by_fields(tail, text, question, remaining, required_prefix=0)]


def execution_reread_passages(unread, text_for, gaps) -> tuple[str, ...]:
    """Choose at most two retained passages with specific signals for unresolved paper fields."""
    fields = {}
    all_fields: dict[str, list[str]] = {}
    for gap in gaps:
        all_fields.setdefault(gap["document_id"], []).append(gap["field"])
        if (cue := _EXECUTION_REREAD_CUES.get(gap["field"])) is not None:
            fields.setdefault(gap["document_id"], {})[gap["field"]] = cue
    candidates = []
    for entry in unread:
        document_id = entry["document_id"]
        section = entry["section"]
        if document_id not in fields or _REFERENCE_SECTION.search(section):
            continue
        body = text_for(document_id)[entry["start"]:entry["end"]]
        section_matches = {field for field in fields[document_id]
                           if (heading := _REREAD_SECTION_CUES.get(field)) and heading.search(section)}
        matches = {field for field, cue in fields[document_id].items() if cue.search(body)}
        # A named contributions/acknowledgment section is worth inspecting even
        # when the field's usual wording is absent from its body.
        matches.update(section_matches & {"role", "funding"})
        if matches:
            priority = len(matches) + len(matches & section_matches)
            candidates.append((priority, entry["passage_id"], {(document_id, field) for field in matches}))
    if not candidates and unread and all_fields:
        # Semantic fallback (HyDE via local E5 or bigram Jaccard) when wording
        # misses strict regex cues on unread non-reference passages.
        by_doc: dict[str, list[dict]] = {}
        for entry in unread:
            doc_id = entry["document_id"]
            if doc_id in all_fields and not _REFERENCE_SECTION.search(entry["section"]):
                by_doc.setdefault(doc_id, []).append(entry)
        field_dims = {
            "sample": "direction", "test_method": "direction",
            "role": "role", "funding": "funding",
            "pain": "pain", "automation": "automation", "integration": "integration",
        }
        for doc_id, entries in by_doc.items():
            doc_text = text_for(doc_id)
            if not doc_text:
                continue
            wrapped = [
                Passage(e["passage_id"], e["section"], e["start"], e["end"], e.get("page"))
                for e in entries
            ]
            target_field = all_fields[doc_id][0]
            dim = field_dims.get(target_field, "direction")
            margin = 0.02 if dim in {"role", "funding"} else 0.005
            picked = rank_passages_hyde(
                wrapped, doc_text, dim, top_k=2,
                contrastive=(dim != "direction"), min_margin=margin,
            )
            if picked:
                return tuple(p.passage_id for p in picked)
    selected = []
    covered = set()
    while candidates and len(selected) < 2:
        best = max(candidates, key=lambda row: (len(row[2] - covered), row[0]))
        if not best[2] - covered:
            break
        selected.append(best[1])
        covered.update(best[2])
        candidates.remove(best)
    return tuple(selected)


# --------------------------------------------------------------------------- #
# planned read resolution (merged from planned_reads.py)
# --------------------------------------------------------------------------- #
_LOCAL_LEVELS = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}


def owned_documents(observations: Sequence[ToolObservation]) -> set[str]:
    """Return document IDs attached to the current opportunity's observations."""
    return {document_id for observation in observations for document_id in observation.document_ids}


def unseen_passages(document: DocumentVersion, text: str, observations: Sequence[ToolObservation],
                    max_document_chars: int) -> list[Passage]:
    """Return retained passages of ``document`` not yet inspected in ``observations``."""
    if document.access_level not in _LOCAL_LEVELS or not text:
        return []
    inspected = {
        value for observation in observations if document.document_id in observation.document_ids
        for value in (observation.article_reading or {}).get("inspected_passages", ())
        if isinstance(value, str)
    }
    return [
        part for part in document_passages(
            document.document_id, text, document.identifiers or {}, max_document_chars)
        if part.passage_id not in inspected
    ]


def select_retained_passages(params: Mapping, document: DocumentVersion, text: str,
                             observations: Sequence[ToolObservation], max_document_chars: int,
                             question: str) -> tuple[str, ...]:
    """Resolve known IDs or a legacy character range to at most two real passages."""
    available = unseen_passages(document, text, observations, max_document_chars)
    if "passage_ids" in params:
        refs = params.get("passage_ids")
        if not isinstance(refs, (list, tuple)) or not all(isinstance(ref, str) for ref in refs):
            return ()
        directory = {part.passage_id for part in available}
        return tuple(dict.fromkeys(ref for ref in refs if ref in directory))[:2]
    bounds = params.get("offset")
    if isinstance(bounds, Mapping):
        bounds = (bounds.get("start"), bounds.get("end"))
    if bounds is None and ("start" in params or "end" in params):
        bounds = (params.get("start"), params.get("end"))
    if bounds is not None:
        if (not isinstance(bounds, (list, tuple)) or len(bounds) != 2
                or any(type(value) is not int for value in bounds)
                or not 0 <= bounds[0] < bounds[1] <= len(text)):
            return ()
        available = [part for part in available if part.start < bounds[1] and bounds[0] < part.end]
    return tuple(part.passage_id for part in rank_passages(available, text, question)[:2])


def observed_candidate(params: Mapping, observations: Sequence[ToolObservation]) -> tuple[
    ToolObservation, ObservationItem,
] | None:
    """Resolve a saved search hit. Explicit IDs take precedence over a legacy URL."""
    observation_id = params.get("observation_id")
    item_id = params.get("item_id")
    supplied_url = params.get("url")
    if bool(observation_id) != bool(item_id):
        return None
    for observation in reversed(observations):
        if not observation.tool.startswith("search_") or not observation.status.usable:
            continue
        if observation_id and observation.observation_id != observation_id:
            continue
        for item in observation.items:
            if not item.url or (item_id and item.item_id != item_id):
                continue
            if supplied_url and util.url_key(item.url) != util.url_key(str(supplied_url)):
                continue
            if item_id or supplied_url:
                return observation, item
    return None


# --------------------------------------------------------------------------- #
# news quote alignment (merged from reading_citations.py)
# --------------------------------------------------------------------------- #
_HAN = r"[\u3400-\u9fff]"
_HAN_GAP = rf"(?<={_HAN})(?={_HAN})"
_HORIZONTAL = r"[ \u00a0\u3000]"
_MODEL_GAP = re.compile(rf"{_HORIZONTAL}*(?:\r\n?|\n){_HORIZONTAL}*|{_HORIZONTAL}+")
_HAN_SPACE = re.compile(rf"(?<={_HAN}) (?={_HAN})")


def align_news_citation(parts: Sequence[dict], quote: object) -> tuple[dict[str, str] | None, str]:
    """Return a visible raw quote and its 1-based original character position."""
    if not isinstance(quote, str) or not quote.strip():
        return None, "not_visible"
    for part in parts:
        offset = part["text"].find(quote)
        if offset >= 0:
            return {"quote": quote, "locator": f"正文字符 {part['start'] + offset + 1}"}, ""

    compact = _HAN_SPACE.sub("", _MODEL_GAP.sub(" ", quote.strip()))
    if not compact or "  " in compact or any(char.isspace() and char != " " for char in compact):
        return None, "not_visible"
    tokens = re.split(rf"( |{_HAN_GAP})", compact)
    pattern = re.compile(
        "".join(
            re.escape(token) if index % 2 == 0 else _HORIZONTAL + ("+" if token else "*")
            for index, token in enumerate(tokens)
        )
    )
    found: set[tuple[int, str]] = set()
    for part in parts:
        body = part["text"]
        offset = 0
        while (match := pattern.search(body, offset)) is not None:
            offset = match.start() + 1
            found.add((part["start"] + match.start(), match[0]))
            if len(found) > 1:
                return None, "ambiguous"
    if found:
        start, original = found.pop()
        return {"quote": original, "locator": f"正文字符 {start + 1}"}, ""
    return None, "not_visible"


# --------------------------------------------------------------------------- #
# annual report table passage pairing (merged from table_context.py)
# --------------------------------------------------------------------------- #
_TABLE_TITLE = (
    r"(?:合并|母公司)利润表|主要会计数据(?:和财务指标)?|(?:公司)?研发投入(?:情况)?"
    r"|(?:重要的?)?在建工程项目本[年期]变动情况|在建工程情况|募集资金使用情况对照表"
)
_TABLE_NUM = r"(?:第[一二三四五六七八九十\d]+[章节]|[（(]?[一二三四五六七八九十\d]+[)）.．、]+)"
_TABLE_END = r"[ \t|｜]*\r?\n"
_TABLE_SEP = r"[ \t|｜]+"
_TABLE_HEADER = re.compile(
    rf"^[ \t]*(?:{_TABLE_NUM}[ \t]*)?(?P<title>{_TABLE_TITLE}){_TABLE_END}"
    rf"(?:[ \t]*20\d\d[ \t]*年[ \t]*1[ \t]*[-–—至][ \t]*12[ \t]*月{_TABLE_END})?"
    r"[ \t]*单位[ \t]*[:：][ \t]*(?:人民币)?[亿万千]?元"
    rf"(?:[ \t]*币种[ \t]*[:：][ \t]*人民币)?{_TABLE_END}"
    r"(?P<columns>[ \t|｜]*(?:项目(?:[ \t\r\n]*名称)?|科目|指标|承诺投资项目)"
    rf"(?:{_TABLE_SEP}附注)?{_TABLE_SEP}(?:20\d\d[ \t]*年|本期|本年|期末|预算|募集资金)"
    rf"[^。\n]{{0,140}}{_TABLE_END})",
    re.MULTILINE,
)
_TABLE_ROW = re.compile(
    r"[ \t|｜]*(?:(?:[一二三四五六七八九十]+、|其中[:：]|(?P<minus>减[ \t]*[:：]))[ \t]*)?"
    r"(?P<label>[\w（）()/、%％-]{2,70})(?: +| *[|｜\t] *)"
    rf"(?:[一二三四五六七八九十]+、\d+{_TABLE_SEP})?"
    r"(?P<value>[-+]?\d[\d,.]*[%％]?|[-—]+)"
    r"(?:[ \t|｜]+[\d.,%％+—\-/]+)*(?:[ \t|｜]+(?:自筹|募集资金|银行贷款))?"
    r"[ \t|｜]*(?:\r?\n|\Z)"
)
_TABLE_CONTINUED = re.compile(rf"[ \t]*(?P<title>{_TABLE_TITLE})[ \t]*[（(]续表?[）)]{_TABLE_END}")
_TABLE_METRIC = re.compile(
    r"营业总?收入|营业成本|税金及附加|销售费用|管理费用|研发(?:费用|投入)|利润总额|净利润|归属于.*净利润"
)
_TABLE_RD_SHARE = re.compile(r"研发投入(?:总额|金额)?(?:占营业收入的?)?(?:比例|占比|比重)")
_TABLE_STOP = re.compile(
    r"(?:小计|合计|总计|项目|项目名称|科目)$|(?:附?表|Table)\d|第[一二三四五六七八九十\d]+[章节]",
    re.IGNORECASE,
)


def _table_specificity(label: str, title: str, columns: str, question: str) -> int:
    if "工程" in title or "募集资金" in title:
        named = (
            len(label) >= 4
            and label in question
            and ("预算" not in question or "预算" in columns)
            and re.search(
                rf"(?:^|[\s：:、，。‘“「]|核对|核实|查询|查找){re.escape(label)}"
                r"(?=$|[\s：:、，。’”」的]|预算|金额|期末|进度)",
                question,
            )
        )
        return 3 if named else 0
    metric = re.sub(r"[（(](?:[亿万千]?元|[%％])[）)]$", "", label)
    exact = metric in question and _TABLE_METRIC.fullmatch(metric)
    if exact and not (metric == "研发投入" and _TABLE_RD_SHARE.search(question)):
        target = rf"(?:利润表)?的?[ \t]*{re.escape(metric)}"
        parent_hit = re.search(r"(?:母公司|单体)" + target, question)
        group_hit = re.search(r"(?:合并|集团)" + target, question)
        if parent_hit or group_hit:
            if (parent_hit and title == "母公司利润表") or (group_hit and title == "合并利润表"):
                return 3
            return 0
    parent = "母公司" in question or "单体" in question
    group = "合并" in question or "集团" in question
    if parent != group and not title.startswith("母公司" if parent else "合并"):
        return 0
    if _TABLE_RD_SHARE.search(question):
        if _TABLE_RD_SHARE.fullmatch(metric):
            return 2
        return int(metric == "研发费用" and "研发费用" in question)
    if exact:
        return 2
    if metric in {"研发投入金额", "研发投入总额"}:
        return int("研发投入" in question)
    return int(metric == "营业收入" and "营收" in question)


def table_passages(
    ranked: Sequence[Passage], text: str, question: str, prior: Sequence[Passage]
) -> tuple[Passage, ...]:
    """Locate one complete header and a requested row in an uninterrupted table."""
    if not re.search(r"收入|营收|利润|研发|成本|税金|费用|预算|工程|项目|募集资金|期末", question):
        return ()
    spans = sorted(ranked, key=lambda span: span.start)
    starts = [span.start for span in spans]
    order = {span: index for index, span in enumerate(ranked)}
    preferred = set(prior)
    best: tuple[Passage, ...] = ()
    priority = (0, True, len(ranked))

    def covering(start: int, end: int) -> list[Passage]:
        first = bisect_right(starts, start) - 1
        last = bisect_right(starts, end - 1) - 1
        if first < 0 or spans[last].end < end:
            return []
        parts = spans[first : last + 1]
        if any(a.end != b.start or a.page != b.page for a, b in pairwise(parts)):
            return []
        return parts

    for header in _TABLE_HEADER.finditer(text):
        parts = covering(header.start(), header.end() - 1)
        if not parts:
            continue
        page = parts[0].page
        cursor = header.end()
        while cursor < len(text):
            if marker := _TABLE_CONTINUED.match(text, cursor):
                end = marker.end()
                if text.startswith(header["columns"], end):
                    end += len(header["columns"])
                continuation = covering(cursor, end - 1)
                if (
                    not page
                    or page != parts[0].page
                    or not continuation
                    or continuation[0].page != page + 1
                    or continuation[0].start != cursor
                    or marker["title"] != header["title"]
                ):
                    break
                page += 1
                cursor = end
                parts.extend(continuation)
            row = _TABLE_ROW.match(text, cursor)
            if not row or _TABLE_STOP.match(row["label"]):
                break
            if row["minus"] and not header["title"].endswith("利润表"):
                break
            cursor = row.end()
            body = covering(row.start(), row.start() + len(row[0].rstrip()))
            if not body or body[0].page != page:
                break
            if len(body) != 1 or not re.search(r"\d", row["value"]):
                continue
            match = _table_specificity(row["label"], header["title"], header["columns"], question)
            if not match:
                continue
            score = (-match, body[0] not in preferred, order[body[0]])
            if score < priority:
                priority = score
                best = tuple(dict.fromkeys([*parts, *body]))
    return best


# --------------------------------------------------------------------------- #
# HyDE-style semantic passage selection (reuses local E5 when available)
# --------------------------------------------------------------------------- #
_HYDE_BACKGROUND_PROTOTYPE = (
    "实际开展材料制备、样品合成、物理或化学表征测试的实验任务与工艺流程。"
)
_HYDE_PROTOTYPES = {
    "direction": "实际开展材料制备、样品合成、物理或化学表征测试的实验任务与工艺流程。",
    "role": (
        "作者贡献、实验分工、谁负责制样表征与导师指导，"
        "Author contributions, performed experiments, supervised."
    ),
    "funding": (
        "致谢、国家自然科学基金、资助经费与批准号，"
        "Acknowledgements, funded by, Grant No."
    ),
    "pain": "制样排队、检测等待、周期过长、人工重复操作、复测返工或数据交接瓶颈。",
    "purchasing_power": "获批设备预算、科研基金项目经费、专项拨款金额与采购归口单位。",
    "automation": "自动化控制软件、程序脚本、LIMS/ELN电子台账、自动进样或闭环数据回传。",
    "willingness": "计划新建、改造或升级实验室平台，发布采购意向、招标公告或试点方案。",
    "integration": "仪器控制接口、API协议、样品载具规格、自动上下样对接与数据导出格式。",
    "compliance": "数据安全、访问权限、审计留存、合规认证、本地化部署或安全联锁边界。",
}


def rank_passages_hyde(
    passages: Sequence[Passage],
    text: str,
    dimension: str,
    *,
    hypothesis: str = "",
    top_k: int = 3,
    contrastive: bool = False,
    min_margin: float = 0.0,
) -> list[Passage]:
    """Rank passages by E5 similarity (or contrastive margin vs body background)."""
    if not passages or top_k <= 0:
        return []
    query = (hypothesis or _HYDE_PROTOTYPES.get(dimension) or dimension).strip()
    if not query:
        return list(passages[:top_k])
    bodies = [text[p.start:p.end] for p in passages]
    from .local_embedding import local_embedding

    encoder = local_embedding()
    if encoder is not None:
        prompts = [query, _HYDE_BACKGROUND_PROTOTYPE, *bodies] if contrastive else [query, *bodies]
        vecs = encoder(prompts)
        if len(vecs) == len(prompts):
            def _cos(a: Sequence[float], b: Sequence[float]) -> float:
                na = sum(x * x for x in a) ** 0.5 or 1.0
                nb = sum(x * x for x in b) ** 0.5 or 1.0
                return sum(x * y for x, y in zip(a, b)) / (na * nb)

            qvec = vecs[0]
            bvec = vecs[1] if contrastive else None
            doc_vecs = vecs[2:] if contrastive else vecs[1:]
            scored = []
            for idx, (part, vec) in enumerate(zip(passages, doc_vecs)):
                score = _cos(qvec, vec)
                if bvec is not None:
                    score -= _cos(bvec, vec)
                    if score < min_margin:
                        continue
                scored.append((-score, idx, part))
            scored.sort(key=lambda row: (row[0], row[1]))
            return [row[2] for row in scored[:top_k]]

    qgrams = {query[i:i + 2] for i in range(max(0, len(query) - 1))} or {query}
    scored_fb = []
    for idx, (part, body) in enumerate(zip(passages, bodies)):
        bgrams = {body[i:i + 2] for i in range(max(0, len(body) - 1))}
        overlap = len(qgrams & bgrams)
        if contrastive and overlap < 2:
            continue
        scored_fb.append((-overlap, idx, part))
    scored_fb.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in scored_fb[:top_k]]
