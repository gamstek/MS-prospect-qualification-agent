"""Parse browser evaluation, question, and comparison turns."""

from __future__ import annotations

import csv
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import io
import re
import unicodedata

from mca_harness.errors import InputError


_HEADERS = {
    "academic": ("姓名", "单位", "研究领域", "官方主页"),
    "industry": ("企业全称", "主材料方向", "证券代码"),
}
_TRACKS = {"学术": "academic", "产业": "industry"}
_COMPANY = re.compile(r"公司|集团|企业|股份|工厂|\b(?:Ltd|Inc|Corp)\b", re.IGNORECASE)
_ACADEMIC_UNIT = re.compile(
    r"大学|学院|科学院|中科院|工程院|学校|医院|实验室|研究(?:所|院|中心|室|机构)|研发中心|"
    r"\b(?:university|college|academy|school|institute|institution|laborator(?:y|ies)|hospital|centre|center)\b",
    re.IGNORECASE,
)
_PIPE = re.compile(r"[|｜]")
_AFFILIATION_SEPARATOR = re.compile(r"[、，]")
_CHINESE_NAME = re.compile(r"[\u3400-\u9fff·]{2,12}")
_NAME_PUNCTUATION = re.compile(r"[、，。;；]")
_COMMAND = re.compile(r"^(追问|问答|对比|比较|评估)(?:\s*([|｜:：])\s*|[ \t]+)")
_FOLLOWUP_FIELD = re.compile(r"[|｜:：]")
_COMPARE_FIELD = re.compile(r"[|｜、;；\r\n]")
_NATURAL_QUESTION = re.compile(
    r"[?？]|为什么|为何|怎么|如何|是不是|能不能|能否|有没有|有哪些|有什么|是否|是什么|是多少|是谁|"
    r"(?:呢|吗)[。！!]*$|^(?:请问|请解释|请介绍|请说明|解释一下|讲讲|说说|聊聊|帮我|给我(?:讲|说|解释)|"
    r"请(?:你)?(?:分析|梳理|列出|总结|写|给出)|分析一下|说明一下|总结一下|"
    r"那么|那(?:这|个|项|笔|位|家|如果)|再(?:详细|说|讲|问|分析)|继续(?:分析|说|讲)|"
    r"换个角度|what\b|why\b|how\b|who\b)|"
    r"^(?:您好|你好|嗨|hello|hi|谢谢)[。！!]*$", re.I,
)
_STRUCTURED_INPUT = re.compile(r"^(?:学术|产业)\s*[|｜]")
_QUESTION_START = re.compile(
    r"^(?:请问|(?:请(?:帮我)?|帮我|继续|再)(?:查|评估|分析|比较)|(?:刚才|上一(?:位|家|个|条|次)|前一个)|"
    r"这(?:位|家|个)|该(?:团队|公司|学者|企业)|(?:how|what|who|why|compare)\b)",
    re.IGNORECASE,
)
_NAMES_JOINED = re.compile(r"[\u3400-\u9fff]{2,4}\s*(?:和|与|及)\s*[\u3400-\u9fff]{2,4}")
_COMPANIES_JOINED = re.compile(r"(?:公司|集团|企业|工厂)\s*(?:和|与|以及|及)\s*\S")
_POSSIBLE_MIXED_NAMES = re.compile(r"^[\u3400-\u9fff]{2,4}\s*(?:和|与)\s*[^\s和与]")

_TURN_FORMAT = "多个评估对象请用换行或「。」分隔。可以直接提问，多对象会话可用「追问 | 对象 | 问题」。"
_FIELDS_FORMAT = "学者请输入「姓名 | 单位 | 研究方向 | 官方主页」，企业请输入「企业全称 | 材料方向 | 证券代码」。"
_AFFILIATION_FORMAT = "请用「姓名 | 单位」明确补充信息。若这里是多个评估对象，请用换行或句号「。」分隔。"
_COMPARE_FORMAT = "请输入「对比 | 对象甲 | 对象乙」，并提供至少两个不同的对象。"
_FOLLOWUP_FORMAT = "请输入「追问 | 对象 | 问题」，其中对象可以写成「姓名（单位）」。"


@dataclass(frozen=True)
class ResearchInput:
    name: str
    track: str
    text: str
    academic_shorthand: str = field(default="", compare=False, repr=False)


@dataclass(frozen=True)
class EvaluationTurn:
    targets: tuple[ResearchInput, ...]


@dataclass(frozen=True)
class FollowupTurn:
    target: str | None
    question: str
    general: bool = False


@dataclass(frozen=True)
class ComparisonTurn:
    targets: tuple[str, ...]


def _name_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _named_reference(value: str) -> bool:
    return bool(value and value.isprintable() and not re.search(r"[?？]", value))


def parse_target(text: str) -> ResearchInput:
    """Parse an explicit record or a name with a clearly identified affiliation."""
    fields = [field.strip() for field in _PIPE.split(text.strip())]
    explicit_track = _TRACKS.get(fields[0])
    if explicit_track:
        fields.pop(0)
    shorthand = fields[0] if len(fields) == 1 and explicit_track != "industry" else ""
    if len(fields) == 1 and _AFFILIATION_SEPARATOR.search(fields[0]):
        parts = [field.strip() for field in _AFFILIATION_SEPARATOR.split(fields[0])]
        if len(parts) != 2 or explicit_track == "industry":
            raise InputError(_AFFILIATION_FORMAT)
        name, unit = parts
        if not (_named_reference(name) and _named_reference(unit) and _ACADEMIC_UNIT.search(unit)
                and not (_ACADEMIC_UNIT.search(name) or _COMPANY.search(name) or _COMPANY.search(unit)
                         or _NAME_PUNCTUATION.search(unit))):
            raise InputError(_AFFILIATION_FORMAT)
        fields = parts
    elif len(fields) == 1 and explicit_track != "industry":
        parts = fields[0].split(maxsplit=1)
        if len(parts) == 2:
            name, unit = parts
            if (_CHINESE_NAME.fullmatch(name) and _ACADEMIC_UNIT.search(unit)
                    and not (_ACADEMIC_UNIT.search(name) or _COMPANY.search(unit) or _NAME_PUNCTUATION.search(unit))
                    and _named_reference(unit)):
                fields = parts
    if not fields or not _named_reference(fields[0]):
        raise InputError(_FIELDS_FORMAT if not fields or not fields[0] else _TURN_FORMAT)
    name = fields[0]
    if (name in {"评估", "追问", "对比", "比较", "冻结对照"} or _QUESTION_START.match(name)
            or _NAME_PUNCTUATION.search(name) or any(value and not value.isprintable() for value in fields)):
        raise InputError(_TURN_FORMAT)

    company = bool(_COMPANY.search(name))
    if not explicit_track and name.startswith(("追问", "对比", "比较")) and not company:
        raise InputError(_TURN_FORMAT)
    if not explicit_track and (_COMPANIES_JOINED.search(name) or _NAMES_JOINED.fullmatch(name)
                               or (company and len(fields) == 1 and _POSSIBLE_MIXED_NAMES.match(name))):
        raise InputError("多个评估对象请用换行或句号「。」分隔。若这是单个名称，可加「学术 |」或「产业 |」明确对象类型。")
    track = explicit_track or ("industry" if company else "academic")
    if len(fields) > len(_HEADERS[track]):
        raise InputError(_FIELDS_FORMAT)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
    writer.writerow(_HEADERS[track])
    writer.writerow(fields)
    return ResearchInput(name, track, buffer.getvalue(), shorthand if track == "academic" else "")


def _academic_input_fields(original: str, name: object, unit: object) -> tuple[str, str] | None:
    if not isinstance(name, str) or not isinstance(unit, str):
        return None
    name, unit = name.strip(), unit.strip()
    if (not _named_reference(name) or not _named_reference(unit) or len(name) > 70 or len(unit) > 160
            or _PIPE.search(name) or _PIPE.search(unit) or _ACADEMIC_UNIT.search(name)):
        return None
    remaining = _name_key(original)
    for field_text in sorted((_name_key(name), _name_key(unit)), key=len, reverse=True):
        before, match, after = remaining.partition(field_text)
        if not match:
            return None
        remaining = before + " " + after
    if re.sub(r"博士生导师|副教授|教授|研究员|院士|博士|老师|来自|就职于|隶属|的|[\s·・(),，、:：-]", "", remaining):
        return None
    return name, unit


def resolve_evaluation_inputs(turn: EvaluationTurn, extract: Callable | None = None) -> EvaluationTurn:
    """Use the model to split shorthand, retaining only fields grounded in the same input line."""
    rows = {index: raw for index, target in enumerate(turn.targets, 1)
            if (raw := target.academic_shorthand)
            and (_ACADEMIC_UNIT.search(raw) or len(raw.split()) >= 2 or any(char in raw for char in "（("))}
    proposals = extract(rows) if extract is not None and rows else None
    resolved = {}
    if isinstance(proposals, Mapping) and isinstance(proposals.get("targets"), list):
        for candidate in proposals["targets"][:len(rows)]:
            if not isinstance(candidate, Mapping) or type(index := candidate.get("index")) is not int or index not in rows:
                continue
            if fields := _academic_input_fields(rows[index], candidate.get("name"), candidate.get("unit")):
                resolved.setdefault(index, parse_target(f"学术 | {fields[0]} | {fields[1]}"))
    targets = {}
    for index, fallback in enumerate(turn.targets, 1):
        target = resolved.get(index, fallback)
        if (index in rows and target.name == rows[index] and _ACADEMIC_UNIT.search(target.name)
                and len(target.name) > 4):
            raise InputError("这条输入中识别到了机构，请补充要评估的姓名。可直接写「姓名 单位」。")
        key = target.track, _name_key(target.text)
        targets.setdefault(key, target)
    return EvaluationTurn(tuple(targets.values()))


def _evaluation(text: str) -> EvaluationTurn:
    targets: dict[tuple[str, str], ResearchInput] = {}
    for number, raw_line in enumerate(text.splitlines(), start=1):
        for record in raw_line.split("。"):
            if not record.strip():
                continue
            try:
                target = parse_target(record)
            except InputError as error:
                if "\n" not in text and "\r" not in text:
                    raise
                raise InputError(f"第 {number} 行输入有误。{error.message}") from error
            key = (target.track, unicodedata.normalize("NFKC", target.text).casefold())
            targets.setdefault(key, target)
    if not targets:
        raise InputError(_TURN_FORMAT)
    return EvaluationTurn(tuple(targets.values()))


def parse_turn(text: str) -> EvaluationTurn | FollowupTurn | ComparisonTurn:
    """Parse a conversation turn without resolving references or starting research."""
    text = text.strip()
    command = _COMMAND.match(text)
    if command is None:
        if text in {"追问", "问答", "对比", "比较"}:
            raise InputError({"追问": _FOLLOWUP_FORMAT, "问答": "请在「问答 |」后输入问题。"}.get(text, _COMPARE_FORMAT))
        if text and not _STRUCTURED_INPUT.match(text):
            first_line = text.splitlines()[0]
            first_field = _PIPE.split(first_line, maxsplit=1)[0]
            if (_NATURAL_QUESTION.search(first_field)
                    or (not _PIPE.search(first_line) and _NATURAL_QUESTION.search(text))):
                return FollowupTurn(None, text)
        return _evaluation(text)

    action, delimiter = command.groups()
    body = text[command.end():]
    if action == "评估":
        return _evaluation(body)
    if action == "问答":
        if not body:
            raise InputError("请在「问答 |」后输入问题。")
        return FollowupTurn(None, body, general=True)
    if action == "追问":
        splitter = _PIPE if delimiter in ("|", "｜") else _FOLLOWUP_FIELD
        fields = [value.strip() for value in splitter.split(body, maxsplit=1)]
        if len(fields) != 2 or not _named_reference(fields[0]) or not fields[1]:
            raise InputError(_FOLLOWUP_FORMAT)
        return FollowupTurn(*fields)

    targets = tuple(value.strip() for value in _COMPARE_FIELD.split(body))
    if (len(targets) < 2 or any(not _named_reference(target) for target in targets)
            or len({_name_key(target) for target in targets}) != len(targets)):
        raise InputError(_COMPARE_FORMAT)
    return ComparisonTurn(targets)
