"""Extract cited search seeds from a retained construction-budget table.

PDF text may wrap a single cell across lines. The normalized project title is
for discovery, while both the column header and row are kept as literal text.
The presence of a row establishes neither procurement scope nor operating status.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

from .. import util

_HEADING = re.compile(r"重要(?:的)?在建工程项目本[年期]变动情况")
_NAME_BUDGET = re.compile(r"(?:项目)?名称[|｜]*预算(?:数|金额)")
_HEADER_END = re.compile(r"资金来源|期末余额|年末余额|预算(?:数|金额)")
_UNIT = re.compile(r"单位\s*[:：]\s*(?:人民币)?((?:亿|万)?元)")
_CURRENCY = re.compile(r"币种\s*[:：]\s*(人民币|港元|美元|欧元)")
_MONEY = re.compile(r"(?<![\w.,(（+-])[+-]?(?:\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+\.\d{2})(?![\w.,%％)）])")
_MONEY_FRAGMENT = re.compile(r"[\d,.]+")
_EMPTY_BUDGET_CELL = re.compile(r"(?:^|[\s|｜])(?:[-—–－]+|/|不适用|未披露|无)\s*[|｜]?\s*$")
_PROJECT_NAME = re.compile(r"项目|工程|基地|产线|改造|平台|扩建|技改|新建|建设|园区")
_BLOCK_END = re.compile(r"^\s*(?:[（(]?[3-9][)）.、]\s*\D|(?:合|小|总)\s*计(?:\s|$|[：:|｜]))")
_FUNDS = re.compile(r"(?:自筹及募股资金|自筹及募集资金|自筹资金|募股资金|募集资金|银行贷款|自筹|其他资金)")
_PAGE_MATTER = re.compile(r"(?:^\d+\s*/\s*\d+$|年度(?:报告|财务报表附注)(?:全文)?$|^\(?续\)?$)")
_PROJECT_ID = re.compile(r"(?:投资项目(?:代码|编号)|项目编号|项目代码)\s*[:：]\s*([A-Z0-9][A-Z0-9-]{5,35})", re.I)
_PROJECT_OWNER = re.compile(r"(?:建设单位|实施单位|项目法人)\s*[:：]\s*([\w（）()·-]{3,60}?(?:有限公司|有限责任公司|股份公司))\b")
_PROJECT_LOCATION = re.compile(r"(?:建设地点|实施地点|项目地点)\s*[:：]\s*([^\s；;。｜|]{3,60})")
_PROGRESS = re.compile(r"工程进度\s*[:：]\s*(\d+(?:\.\d+)?\s*[%％])")
_REPORT_MASTHEAD = re.compile(r".{2,70}(?:19|20)\d{2}\s*年\s*(?:(?:半)?年度|第[一二三四1-4]季度)?\s*"
                              r"(?:财务报告|财务报表附注|报告)(?:全文)?$")
_TITLE_FRAGMENT = re.compile(r"(?:[A-Z]{1,3}\d{1,4}[- ]*)?[\u3400-\u9fff]{1,10}")
_TITLE_END = re.compile(r"(?:改造)?(?:项目|工程|基地|产线|平台)$")
_ROW_END = re.compile(r"\d+(?:\.\d+)?\s*[%％]\s*(?:在\s*建\s*中|已\s*完\s*工|已\s*投\s*产)(?:\s+\S{1,15})?$")
_BALANCE_HEADING = re.compile(r"在建工程情况(?:[（(]续[)）])?(?:单位[:：](?:人民币)?(?:亿|万)?元)?项目"
                              r"期末余额期初余额(?:账面余额减值准备账面价值){2}")
_BALANCE_VALUE = re.compile(r"(?<![\w.,+-])(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{1,2}(?=\s|$)")
_BALANCE_NUMBER_LINE = re.compile(r"[\d.,\s—–－-]+")
_BALANCE_COLUMNS = re.compile(r"账面余额|减值准备|账面价值")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", util.nfkc(text))


def _construction_balance_header(lines: Sequence[str]) -> tuple[int, str]:
    for start, line in enumerate(lines):
        if not re.fullmatch(r"(?:\(1\)|1[.、])?在建工程情况(?:\(续\))?", _compact(line)):
            continue
        compact = ""
        for end in range(start, min(start + 16, len(lines))):
            compact += _compact(lines[end])
            if _BALANCE_HEADING.search(compact):
                return end + 1, "\n".join(lines[start:end + 1])
    return -1, ""


def is_construction_balance_page(text: str) -> bool:
    """Find the named balance table, excluding the generic section and totals."""
    return bool(_construction_balance_header(text.splitlines())[1])


def has_report_issuer(text: str, issuer: str) -> bool:
    """Check the report masthead or a line-wrapped cover rather than body mentions."""
    lines = [line.strip() for line in text[:1300].splitlines() if line.strip()][:6]
    prefix = _compact(issuer)
    if not prefix:
        return False
    for i, line in enumerate(lines):
        for candidate in (line, " ".join(lines[i:i + 2])):
            given = _compact(candidate).removeprefix(prefix)
            if len(given) < len(_compact(candidate)) and re.match(r"(?:19|20)\d{2}年", given):
                if _REPORT_MASTHEAD.fullmatch(candidate):
                    return True
    return False


def _next_report_body(lines: Sequence[str], masthead: str) -> int:
    if not (lines and _REPORT_MASTHEAD.fullmatch(lines[0].strip())
            and _compact(lines[0]) == _compact(masthead)):
        return 0
    return 2 if len(lines) > 1 and lines[1].strip().isdigit() else 1


def has_construction_balance_continuation(page: str, following: str) -> bool:
    """Identify a possible title-only continuation of the last row for excerpting."""
    lines, next_lines = page.splitlines(), following.splitlines()
    if not lines or not (start := _next_report_body(next_lines, lines[0])) or start >= len(next_lines):
        return False
    return bool(_BALANCE_NUMBER_LINE.fullmatch(lines[-1]) and _TITLE_FRAGMENT.fullmatch(next_lines[start]))


def _named_balance_row(lines: Sequence[str], start: int, next_lines: Sequence[str], wanted: str
                       ) -> tuple[str, str, str] | None:
    title_lines = []
    for i in range(start, min(start + 12, len(lines))):
        line = lines[i]
        number = _BALANCE_VALUE.search(line)
        part = line[:number.start()].strip() if number else line.strip()
        if part:
            if not re.search(r"[\u3400-\u9fff]", part) or re.search(r"[。；;：:]", part):
                return None
            title_lines.append(part)
        title = util.norm_for_match("".join(title_lines)).casefold()
        if not title or not wanted.startswith(title):
            return None
        if not number:
            continue
        tail_at = i + 1
        while tail_at < len(lines) and _BALANCE_NUMBER_LINE.fullmatch(lines[tail_at]):
            tail_at += 1
        if not re.search(r"[1-9]", number[0]):
            return None
        if title == wanted:
            return "\n".join(lines[start:tail_at]), "", title
        # A title can resume only immediately after the same issuer/report masthead.
        if tail_at != len(lines) or not (begin := _next_report_body(next_lines, lines[0])):
            return None
        for end in range(begin, min(begin + 8, len(next_lines))):
            if not _TITLE_FRAGMENT.fullmatch(next_lines[end].strip()):
                return None
            continuation = "\n".join(next_lines[begin:end + 1])
            continued = title + util.norm_for_match(continuation).casefold()
            if continued == wanted:
                rest = next_lines[end + 1:]
                if not rest or re.match(r"^(?:续|第?[一二三四五六七八九十\d]+期|扩建|扩产)", rest[0].strip()):
                    return None
                if not (re.match(r"^(?:[（(]\d+[)）]|合\s*计|总\s*计|小\s*计)", rest[0].strip())
                        or any(_BALANCE_VALUE.search(line) for line in rest[:5])):
                    return None
                return "\n".join(lines[start:tail_at]), "\n".join(next_lines[:end + 1]), title
            if not wanted.startswith(continued):
                return None
        return None
    return None


def construction_progress_row(text: str, ranges: Sequence[Sequence[int]], title: str) -> dict | None:
    """Find a unique named row with a numeric balance, without interpreting its columns."""
    wanted = util.norm_for_match(title).casefold()
    if (not 8 <= len(wanted) <= 100 or not _TITLE_END.search(wanted)
            or re.match(r"(?:在建工程|合计|小计|其他|其它|本公司|本期)", wanted)):
        return None
    pages = [text[span[0]:span[1]].splitlines() if isinstance(span, (tuple, list)) and len(span) == 2
             and all(isinstance(i, int) for i in span) and 0 <= span[0] < span[1] <= len(text)
             else [] for span in ranges]
    matches = []
    for i, lines in enumerate(pages):
        start, header = _construction_balance_header(lines)
        if not header:
            continue
        following = pages[i + 1] if i + 1 < len(pages) else ()
        for index in range(start, min(start + 80, len(lines))):
            line = lines[index].strip()
            if re.match(r"^(?:[（(]\d+[)）]|合\s*计|总\s*计|小\s*计)", line):
                break
            if not line:
                continue
            pair = _named_balance_row(lines, index, following, wanted)
            if pair:
                row, continuation, head = pair
                matches.append({"page": i + 1, "header_quote": header, "row_quote": row,
                                "continuation_quote": continuation, "title_on_page": head})
    return matches[0] if len(matches) == 1 else None


def _display_column(line: str, char: int) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in {"F", "W"} else 1 for c in line[:char])


def _balance_value_layout_rows(lines: Sequence[str], title: str, title_edge: int, low: float, high: float
                               ) -> list[str]:
    located = []
    for index, line in enumerate(lines):
        if re.match(r"^(?:\(\d+\)|合计|小计|总计)", _compact(line)):
            break
        name = ""
        value_cells = []
        for part in lines[index:index + 12]:
            label = "".join(cell[0] for cell in re.finditer(r"\S+", part)
                            if _display_column(part, cell.end()) <= title_edge)
            if not label:
                break
            name += util.norm_for_match(label).casefold()
            if not title.startswith(name):
                break
            value_cells.extend(match[0] for match in _BALANCE_VALUE.finditer(part)
                               if low <= _display_column(part, match.start())
                               and _display_column(part, match.end()) <= high)
            if name == title:
                if len(value_cells) == 1:
                    located.append(value_cells[0])
                break
    return located


def has_positive_closing_book_value(layout: str, row: dict) -> bool:
    """Prove a positive value in the closing column using the PDF's text positions."""
    lines = layout.splitlines()
    for index, line in enumerate(lines):
        heading = _compact(line)
        if not re.fullmatch(r"(?:\(1\)|1[.、])?在建工程情况(?:\(续\))?", heading):
            continue
        for col_index in range(index + 1, min(index + 8, len(lines))):
            header = lines[col_index]
            columns = list(_BALANCE_COLUMNS.finditer(header))
            if [label[0] for label in columns] != ["账面余额", "减值准备", "账面价值"] * 2:
                continue
            group_headers = _compact("".join(lines[index + 1:col_index]))
            if not re.search(r"项目期末余额期初余额$", group_headers):
                return False
            centers = [_display_column(header, label.start()) + 4 for label in columns]
            low, high = (centers[1] + centers[2]) / 2, (centers[2] + centers[3]) / 2
            values = _balance_value_layout_rows(lines[col_index + 1:], row["title_on_page"], centers[0] - 4, low, high)
            return bool(len(values) == 1 and re.search(r"[1-9]", values[0])
                        and values[0] in {match[0] for match in _BALANCE_VALUE.finditer(row["row_quote"])})
    return False


def is_construction_budget_page(page: str) -> bool:
    compact = _compact(page)
    heading = _HEADING.search(compact)
    return bool(heading and _NAME_BUDGET.search(compact, heading.end(), heading.end() + 250))


def _amount_in(line: str) -> re.Match[str] | None:
    for match in _MONEY.finditer(line):
        suffix = line[match.end():].strip().lstrip("|｜").strip()
        if not suffix or re.match(r"(?:[+-]?\d|[-—–](?:\s|$)|自筹|募股|募集|银行贷款)", suffix):
            return match
    return None


def has_construction_budget_continuation(page: str, *, previous_page: str = "") -> bool:
    """Whether the immediately following page plausibly continues the budget columns."""
    lines = page.splitlines()
    for index, line in enumerate(lines[:38]):
        if _BLOCK_END.match(line):
            break
        if re.search(r"工程物资|固定资产清理|生产性生物资产|其他非流动资产|无形资产", _compact(line)):
            return False
        if match := _amount_in(line):
            context = " ".join([*lines[max(0, index - 9):index], line[:match.start()]])
            if _PROJECT_NAME.search(context) and _MONEY.search(line, match.end()):
                return True
    if previous_page:
        previous = previous_page.splitlines()
        row_start, header = _table_header(previous)
        return bool(header and _split_title_at_page_break(previous[row_start:], lines, previous[0]))
    return False


def _table_header(lines: Sequence[str]) -> tuple[int, str]:
    """Locate the literal heading and the last named column before the first row."""
    for start, line in enumerate(lines):
        current = _compact(line)
        if _HEADING.search(current) or ("重要" in current and
                _HEADING.search(_compact("".join(lines[start:start + 2])))):
            break
    else:
        return -1, ""
    offsets = []
    compact = ""
    for line in lines[start:start + 85]:
        if _amount_in(line) or _BLOCK_END.match(line):
            break
        compact += _compact(line)
        offsets.append(len(compact))
    heading = _HEADING.search(compact)
    if not heading or not (columns := _NAME_BUDGET.search(compact, heading.end(), heading.end() + 250)):
        return -1, ""
    ends = [match.end() for match in _HEADER_END.finditer(compact, columns.start())]
    if not ends:
        return -1, ""
    end = start + next(index for index, offset in enumerate(offsets) if offset >= ends[-1]) + 1
    return end, "\n".join(lines[start:end])


def _trim_previous_row_funds(lines: list[str]) -> list[str]:
    cut = 0
    if not lines:
        return lines
    for end in range(1, min(7, len(lines)) + 1):
        if _FUNDS.fullmatch(_compact("".join(lines[:end]))):
            cut = end
    return lines[cut:]


def _literal_field(pattern: re.Pattern, raw: str) -> str:
    match = pattern.search(raw)
    return match.group(1).strip() if match else ""


def _normalized_title(lines: Sequence[str]) -> str:
    title = util.nfkc(" ".join(lines)).strip(" \t|｜")
    for pattern in (_PROJECT_ID, _PROJECT_OWNER, _PROJECT_LOCATION):
        title = pattern.sub("", title)
    title = re.sub(r"\(\s*\)|（\s*）", "", title)
    # A pypdf line break between two Chinese fragments or digits remains a
    # separator in the literal proof. Remove it only from the search title.
    title = re.sub(r"(?<=[\u3400-\u9fff\d])\s+(?=[\u3400-\u9fff\d])", "", title)
    return util.norm_text(title).strip(" ,，:：;；|｜()（）")


def _split_title_at_page_break(previous: Sequence[str], following: Sequence[str],
                               masthead: str) -> tuple[str, str, str] | None:
    """Locate a split name when the continuation has only its tail before the totals.

    The first page can have several narrow, interleaved amount columns. Both
    page fragments are kept exactly as extracted, with no reconstructed amount.
    """
    if (not following or not _REPORT_MASTHEAD.fullmatch(following[0].strip())
            or _compact(following[0]) != _compact(masthead)):
        return None
    begin = 2 if len(following) > 1 and following[1].strip().isdigit() else 1
    next_row = following[begin:begin + 13]
    end = next((i for i, line in enumerate(next_row) if _BLOCK_END.match(line.strip())), None)
    if not end:
        return None
    tail = next_row[:end]
    if not all(_TITLE_FRAGMENT.fullmatch(line.strip()) for line in tail):
        return None
    if not previous or not _ROW_END.search(previous[-1].strip()):
        return None
    body_end = len(previous) - 1
    body_start = body_end
    while body_start and _MONEY_FRAGMENT.fullmatch(previous[body_start - 1].strip()):
        body_start -= 1
    if body_end - body_start < 2:
        return None
    title_start = body_start
    while title_start and _TITLE_FRAGMENT.fullmatch(previous[title_start - 1].strip()):
        title_start -= 1
    if title_start == body_start:
        return None
    first = _normalized_title(previous[title_start:body_start])
    title = _normalized_title([*previous[title_start:body_start], *tail])
    if not (3 <= len(first) and 8 <= len(title) <= 100 and not _TITLE_END.search(first) and _TITLE_END.search(title)):
        return None
    return title, "\n".join(previous[title_start:]), "\n".join(tail)


def _is_plausible_project_title(title: str) -> bool:
    """Reject numeric/delimiter-heavy table bleed regardless of layout or currency."""
    compact = re.sub(r"\s+", "", title)
    if not compact:
        return False
    letters = sum(
        1 for ch in compact if "\u3400" <= ch <= "\u9fff" or (ch.isascii() and ch.isalpha())
    )
    numeric = sum(1 for ch in compact if ch.isdigit() or ch in ",.%％/")
    return letters >= 4 and letters / len(compact) >= 0.45 and numeric <= letters


def _records_on_page(lines: Sequence[str], page: int, header_page: int, header: str) -> list[dict]:
    output = []
    title_lines: list[str] = []
    for line in lines:
        if _BLOCK_END.match(line.strip()):
            break
        if not line.strip() or _PAGE_MATTER.search(line.strip()):
            title_lines.clear()
            continue
        if not (match := _amount_in(line)):
            title_lines.append(line)
            if len(title_lines) > 24:
                title_lines.clear()
            continue
        pending = _trim_previous_row_funds(title_lines)
        prefix = line[:match.start()]
        empty_budget = _EMPTY_BUDGET_CELL.search(prefix)
        title_end = len(pending)
        if not prefix.strip(" |｜"):
            while title_end and _MONEY_FRAGMENT.fullmatch(pending[title_end - 1].strip()):
                title_end -= 1
        number_parts = pending[title_end:]
        # Narrow PDF columns can emit the ends of an opening balance as the first
        # valid looking number, e.g. 156, / 580, / 000. / 00 / 9,57 / 8,28 / 7.65.
        wrapped_budget = any(re.search(r"[,.]", part) for part in number_parts)
        name_lines = pending[:title_end] if wrapped_budget else pending
        title = _normalized_title([*name_lines, prefix[:empty_budget.start()] if empty_budget else prefix])
        # Strip leading percent/source-column bleed left over from the previous row.
        title = re.sub(
            r"^[%％\s]+(?:(?:其他|其它|自筹|募股|募集资金|自有资金|贷款)\s*)*",
            "", title,
        ).strip()
        title_lines.clear()
        if not (6 <= len(title) <= 100 and _PROJECT_NAME.search(title)
                and _is_plausible_project_title(title)):
            continue
        if re.match(r"^(?:合计|小计|总计|其他项目|本期|本年|本公司|其中|公司合计)", title):
            continue
        row = "\n".join([*pending, line])
        data = {"project_title": title, "page": page, "header_page": header_page,
                "row_quote": row, "header_quote": header}
        if not (empty_budget or wrapped_budget):
            if unit := _literal_field(_UNIT, header):
                data["budget_amount"] = match.group().replace(",", "")
                data["budget_unit"] = unit
            if currency := _literal_field(_CURRENCY, header):
                data["currency"] = currency
        for key, pattern in (("project_id", _PROJECT_ID), ("stated_entity", _PROJECT_OWNER),
                             ("stated_location", _PROJECT_LOCATION), ("reported_progress", _PROGRESS)):
            if value := _literal_field(pattern, row):
                data[key] = value
        output.append(data)
    return output


def construction_budget_rows(text: str, pdf_page_ranges: Sequence[Sequence[int]],
                             budget_pages: Sequence[int] = ()) -> list[dict]:
    """Extract rows from verified physical page ranges without guessing missing columns."""
    found: dict[str, dict] = {}
    selected = set(budget_pages)
    header_page = 0
    header = ""
    header_masthead = ""
    header_page_lines: Sequence[str] = ()
    for page, bounds in enumerate(pdf_page_ranges, start=1):
        if len(bounds) != 2:
            continue
        start, end = bounds
        if not (0 <= start < end <= len(text)):
            continue
        if selected and page not in selected and page - 1 not in selected:
            continue
        content = text[start:end]
        lines = content.splitlines()
        row_start, candidate_header = _table_header(lines)
        if candidate_header:
            header, header_page = candidate_header, page
            header_page_lines = lines[row_start:]
            header_masthead = lines[0]
        rows = []
        if candidate_header:
            rows = _records_on_page(header_page_lines, page, header_page, header)
        elif header and page == header_page + 1:
            if pair := _split_title_at_page_break(header_page_lines, lines, header_masthead):
                title, row_quote, continuation_quote = pair
                rows = [{"project_title": title, "page": header_page, "header_page": header_page,
                         "row_quote": row_quote, "header_quote": header,
                         "continuation_page": page, "continuation_quote": continuation_quote,
                         "budget_status": "columns_need_verification"}]
            elif (has_construction_budget_continuation(content)
                  and (not re.search(r"[（(]续[)）]", content[:150]) or _NAME_BUDGET.search(_compact(content[:450])))):
                # Other continuation pages may contain only percentages or interest, not budgets.
                rows = _records_on_page(lines, page, header_page, header)
        for row in rows:
            key = util.norm_for_match(row["project_title"]).casefold()
            original = found.setdefault(key, row)
            budget_fields = ("budget_amount", "budget_unit", "currency")
            if any(original.get(field) != row.get(field) for field in budget_fields):
                for field in budget_fields:
                    original.pop(field, None)
            for field in ("stated_entity", "stated_location", "project_id", "reported_progress"):
                if row.get(field) != original.get(field):
                    original.pop(field, None)
    return list(found.values())
