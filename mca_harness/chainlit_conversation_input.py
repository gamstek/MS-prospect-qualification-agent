"""Parse explicit browser evaluation, follow-up, and comparison turns."""

from __future__ import annotations

import csv
from dataclasses import dataclass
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
_NAME_PUNCTUATION = re.compile(r"[、，。;；]")
_COMMAND = re.compile(r"^(追问|对比|比较|评估)(?:\s*([|｜:：])\s*|[ \t]+)")
_FOLLOWUP_FIELD = re.compile(r"[|｜:：]")
_COMPARE_FIELD = re.compile(r"[|｜、;；\r\n]")
_QUESTION_START = re.compile(
    r"^(?:请问|(?:请(?:帮我)?|帮我|继续|再)(?:查|评估|分析|比较)|(?:刚才|上一(?:位|家|个|条|次)|前一个)|"
    r"这(?:位|家|个)|该(?:团队|公司|学者|企业)|(?:how|what|who|why|compare)\b)",
    re.IGNORECASE,
)
_NAMES_JOINED = re.compile(r"[\u3400-\u9fff]{2,4}\s*(?:和|与|及)\s*[\u3400-\u9fff]{2,4}")
_COMPANIES_JOINED = re.compile(r"(?:公司|集团|企业|工厂)\s*(?:和|与|以及|及)\s*\S")
_POSSIBLE_MIXED_NAMES = re.compile(r"^[\u3400-\u9fff]{2,4}\s*(?:和|与)\s*[^\s和与]")

_TURN_FORMAT = "多个评估对象请用换行或句号「。」分隔。追问请用「追问 | 对象 | 问题」，对比请用「对比 | 对象甲 | 对象乙」。"
_FIELDS_FORMAT = "学者请输入「姓名 | 单位 | 研究方向 | 官方主页」，企业请输入「企业全称 | 材料方向 | 证券代码」。"
_AFFILIATION_FORMAT = "请用「姓名 | 单位」明确补充信息。若这里是多个评估对象，请用换行或句号「。」分隔。"
_COMPARE_FORMAT = "请输入「对比 | 对象甲 | 对象乙」，并提供至少两个不同的对象。"
_FOLLOWUP_FORMAT = "请输入「追问 | 对象 | 问题」，其中对象可以写成「姓名（单位）」。"


@dataclass(frozen=True)
class ResearchInput:
    name: str
    track: str
    text: str


@dataclass(frozen=True)
class EvaluationTurn:
    targets: tuple[ResearchInput, ...]


@dataclass(frozen=True)
class FollowupTurn:
    target: str
    question: str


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
    return ResearchInput(name, track, buffer.getvalue())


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
        if text in {"追问", "对比", "比较"}:
            raise InputError(_FOLLOWUP_FORMAT if text == "追问" else _COMPARE_FORMAT)
        return _evaluation(text)

    action, delimiter = command.groups()
    body = text[command.end():]
    if action == "评估":
        return _evaluation(body)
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
