"""Index continuous passages of the retained original for local rereading."""

from __future__ import annotations

import re
from dataclasses import dataclass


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
_EXECUTION_REREAD_CUES = {
    "role": re.compile(r"作者(?:贡献|分工)|author contributions?|carried out|performed|conducted|负责|实施|承担", re.I),
    "actual_activity": re.compile(r"实际(?:测试|测量)|上机记录|送样|委托|共享平台|test(?:ing)? facility|"
                                  r"measurements? (?:at|using)|performed|instrument", re.I),
    "sample": re.compile(r"制样|制备|合成|sample preparation|synthesis|(?:samples?|films?) (?:were|was) grown", re.I),
}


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


def select_passages(ranked: list[Passage], text: str, question: str, limit: int, *,
                    required_prefix: int = 1) -> list[Passage]:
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


def execution_reread_passages(unread, text_for, gaps) -> tuple[str, ...]:
    """Choose at most two retained passages with specific signals for unresolved paper fields."""
    fields = {}
    for gap in gaps:
        if (cue := _EXECUTION_REREAD_CUES.get(gap["field"])) is not None:
            fields.setdefault(gap["document_id"], {})[gap["field"]] = cue
    candidates = []
    for entry in unread:
        document_id = entry["document_id"]
        section = entry["section"]
        if document_id not in fields or _REFERENCE_SECTION.search(section):
            continue
        body = text_for(document_id)[entry["start"]:entry["end"]]
        matches = {field for field, cue in fields[document_id].items() if cue.search(body)}
        if matches:
            priority = len(matches) + int("role" in matches and "contribution" in section.casefold())
            candidates.append((priority, entry["passage_id"], {(document_id, field) for field in matches}))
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
