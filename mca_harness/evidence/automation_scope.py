"""Identify automation excerpts that require laboratory or operator verification."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

from .. import util

AUTOMATION_CONTEXT_REASON = "AUTOMATION_CONTEXT_ONLY"
PUBLIC_TRAINING_REASON = "公共仪器培训只证明平台活动，须核本人或课题组的实际实验操作。"
PUBLIC_TRAINING_NEXT_STEP = "查具名课题组的上机记录、测试单或实验分工原件。"
PRODUCTION_REASON = "生产线控制和生产记录只说明生产流程，须另查实验设备或样品流程。"
QUALITY_CONTEXT_REASON = "质量体系和检测中心名称只说明管理或设施背景，须另查具体实验自动化。"

_CLAUSE = re.compile(r"[。；;!?！？\r\n]|(?<=\w)\.(?=\s)")
_TRAINING = re.compile(
    r"培训|上机考核|讲座|实操教学|\b(?:training|workshop|tutorial)\b", re.IGNORECASE
)
_PUBLIC = re.compile(
    r"全校|面向.{0,12}(?:师生|用户)|共享|公共|开放报名|分析测试中心|大型仪器|"
    r"\b(?:shared|public|core) (?:instrument|equipment|facilit|lab)",
    re.IGNORECASE,
)
_PRODUCTION = re.compile(
    r"生产线|产线|生产设备|产能|量产|生产(?:记录|过程|控制|环节|工序|数据|车间|模式|成本|效率)|"
    r"生产制造|生产管理|自主生产|委托加工生产|技术合作生产|"
    r"制造(?:执行系统|流程|环节|工序|车间)|包装线|流水线|"
    r"\b(?:production|manufacturing|assembly) (?:line|floor|record|process)",
    re.IGNORECASE,
)
_PRODUCTION_AUTOMATION = re.compile(
    r"(?:自动化?|智能化)(?:生产|制造)|(?:生产|制造)自动化|"
    r"\b(?:production|manufacturing|assembly) automation\b|"
    r"\bautomated (?:production|manufacturing)\b",
    re.IGNORECASE,
)
_QUALITY = re.compile(r"质量(?:管理|保证|控制)?体系|ISO\s*9001|质量管理数字化", re.IGNORECASE)
_TEST_CENTER = re.compile(r"检测中心|分析测试中心|检验中心|测试中心")
_EXPERIMENT = re.compile(
    r"实验(?:室|设备|仪器|数据|记录|流程|平台|自动化)|试验(?:室|数据|流程|平台)|"
    r"仪器(?:自动|程控)|"
    r"(?:检测|测试|检验|分析)(?:文件|报告|仪器|数据|台账)|"
    r"样品|试样|制样|进样|复测|表征|来料检验|实验室信息管理系统|"
    r"(?<![a-z0-9])(?:LIMS|ELN|XRD|SEM|TEM|HPLC)(?![a-z0-9])|"
    r"\b(?:laborator\w*|experiments?|samples?|specimens?|autosamplers?)\b",
    re.IGNORECASE,
)
_DIGITAL_OPERATION = re.compile(
    r"自动(?:化|控制|进样|配液|采集|检测|测试|测量|取样|制样|传输|回传|放行|记录|写入)|"
    r"扫码|程序控(?:制|温)|程控|闭环控制|控制(?:软件|程序|脚本)|"
    r"(?:数字化|电子)(?:记录|台账|签核|实验记录|追溯)|实验室信息管理系统|"
    r"(?<![a-z0-9])(?:LIMS|ELN|PLC|SCADA|DCS|MES)(?![a-z0-9])|"
    r"\b(?:automated|automation|autosamplers?|computer.controlled|closed[- ]loop control|"
    r"(?:script|software).{0,30}control(?:s|led|ling)?)\b",
    re.IGNORECASE,
)
_LAB_FACILITY = re.compile(r"实验室|检测中心|测试中心|试验室|\blaborator\w*\b", re.IGNORECASE)
_UNREALIZED = re.compile(
    r"尚未|未曾|从未|暂未|未部署|未使用|未启用|没有|计划|拟(?:采购|部署|采用|建设|启用)"
)
_ALL_MANUAL = re.compile(
    r"(?:全程|全部|全为|均|仅)[^，,。；;]{0,12}(?:手工|手动|人工)|全手工|"
    r"\b(?:entirely|fully|all) manual\b",
    re.IGNORECASE,
)
_NO_DIGITAL_RECORD = re.compile(
    r"(?:无|不留存|不保留|没有|未形成|未保存)(?:相关)?(?:电子|数字(?:化)?)(?:记录|台账)|"
    r"(?:仅|只)(?:留存|使用|保留)?纸质(?:记录|台账)|"
    r"\b(?:no|without) (?:digital|electronic) records?\b",
    re.IGNORECASE,
)


def automation_clauses(passage: str) -> Iterator[str]:
    """Yield individual statements from one cited excerpt."""
    return (clause.strip() for clause in _CLAUSE.split(passage) if clause.strip())


def public_instrument_training(passage: str) -> bool:
    """Identify the scope of an open or shared-facility training notice."""
    return bool(_PUBLIC.search(passage) and _TRAINING.search(passage))


def training_clause(passage: str) -> bool:
    """Flag a training statement independently of whether the audience is named."""
    return bool(_TRAINING.search(passage))


def laboratory_automation(passage: str) -> bool:
    """Require a concrete digital operation and laboratory context in one statement."""
    return any(
        not (_TRAINING.search(clause) or _UNREALIZED.search(clause))
        and not (_PRODUCTION.search(clause) and not _LAB_FACILITY.search(clause))
        and _DIGITAL_OPERATION.search(_PRODUCTION_AUTOMATION.sub("", clause))
        and (_EXPERIMENT.search(clause) or "高通量自动化" in clause)
        for sentence in automation_clauses(passage)
        for clause in re.split(r"[，,]", sentence)
    )


def industrial_automation_context(passage: str) -> str:
    """Explain why the cited industrial context needs an experimental original."""
    if laboratory_automation(passage):
        return ""
    if _PRODUCTION_AUTOMATION.search(passage) or _PRODUCTION.search(passage):
        return PRODUCTION_REASON
    return (
        QUALITY_CONTEXT_REASON if _QUALITY.search(passage) or _TEST_CENTER.search(passage) else ""
    )


def manual_experiment_without_digital_records(passage: str) -> bool:
    """Require an explicit lab counterexample before verifying automation at zero."""
    return any(
        not (
            (_PRODUCTION.search(clause) or _PRODUCTION_AUTOMATION.search(clause))
            and not _LAB_FACILITY.search(clause)
        )
        and not _TRAINING.search(clause)
        and _EXPERIMENT.search(clause)
        and _ALL_MANUAL.search(clause)
        and _NO_DIGITAL_RECORD.search(clause)
        for clause in automation_clauses(passage)
    )


# --------------------------------------------------------------------------- #
# production capacity vs. lab operating evidence (merged from lab_capacity.py)
# --------------------------------------------------------------------------- #
PAIN_PRODUCTION_CAPACITY = "PAIN_PRODUCTION_CAPACITY"

_CAP_PRODUCTION = re.compile(
    r"产能|产销|产量|产值|销量|销售量|库存量|年产|产线|生产(?!基地)|"
    r"生产基地.{0,6}利用率|吨[/每]年|吨·年-1|"
    r"(?:production|manufacturing)(?:capacity|line|output|volume)|tonnes?/(?:year|yr)",
    re.I,
)
_CAP_LAB = re.compile(
    r"实验室|试验室|实验设备|试验设备|仪器|样品|试样|制样|送样|送检|检测|检验|"
    r"测量|表征|复测|返测|上机|化验|质检|签核|批次放行|laboratory|samples?|instruments?",
    re.I,
)
_CAP_BURDEN = re.compile(
    r"排队|积压|等待|延误|瓶颈|耗时|工时|周转|利用率|复测|返测|吞吐|重复操作|"
    r"backlog|queue|waitingtime|turnaround|utili[sz]ation",
    re.I,
)
_CAP_SPARE = re.compile(r"余量充足|富余|空闲|(?:无|无需|没有|未出现)(?:排队|等待|积压|瓶颈|困难)")
_CAP_UNOBSERVED = re.compile(r"未披露|未报告|未提供|未统计|未记录|暂无数据|尚待核实")
_CAP_NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?%?")
_CAP_BOUNDARY = re.compile(r"[。;!?\r\n]|,(?!\d)")


def _production_row(source: str, excerpt: str) -> bool:
    start = source.find(excerpt)
    if start < 0:
        return False
    end = start + len(excerpt)
    before = re.split(r"[。;!?]", source[max(0, start - 120) : start])[-1]
    after = re.split(r"[。;!?]", source[end : end + 24])[0]
    return bool(_CAP_PRODUCTION.search(before + excerpt + after))


def _lab_clause(clause: str, level: int) -> bool:
    if (
        not _CAP_LAB.search(clause)
        or _CAP_PRODUCTION.search(clause)
        or _CAP_UNOBSERVED.search(clause)
    ):
        return False
    if level == 0:
        return bool(_CAP_SPARE.search(clause))
    if level == 1 and re.search(r"预约|须知|操作规程", clause):
        return True
    if _CAP_SPARE.search(clause) or not _CAP_BURDEN.search(clause):
        return False
    return level < 4 or bool(_CAP_NUMBER.search(clause))


def _lab_clauses(part: str, level: int) -> list[str]:
    return [
        util.norm_text(clause)
        for clause in _CAP_BOUNDARY.split(util.nfkc(part))
        if _lab_clause(util.norm_for_match(clause), level)
    ]


def lab_capacity_evidence(
    text: str, passages: Sequence[str], fact: str, *, level: int
) -> str | None:
    """Isolate laboratory observations when production data are cited."""
    excerpts = tuple(util.norm_for_match(part) for part in passages)
    if not any(_CAP_PRODUCTION.search(part) for part in excerpts):
        fragments = [
            part for part in excerpts
            if re.search(r"\d|利用率|余量|负荷|百分之", part) and not _CAP_LAB.search(part)
        ]
        if not fragments:
            return None
        source = util.norm_for_match(text)
        if not any(_production_row(source, part) for part in fragments):
            return None

    observations = [clause for part in passages for clause in _lab_clauses(part, level)]
    assertion = util.norm_for_match(fact)
    if _CAP_PRODUCTION.search(assertion):
        assertion = util.norm_for_match("。".join(_lab_clauses(fact, level)))
        if not assertion:
            return ""
    numbers = set(_CAP_NUMBER.findall(assertion))
    matches = []
    for clause in observations:
        value = util.norm_for_match(clause)
        if "利用率" in assertion and "利用率" not in value:
            continue
        if numbers <= set(_CAP_NUMBER.findall(value)):
            matches.append(clause)
    return "。\n".join(matches)
