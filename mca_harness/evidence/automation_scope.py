"""Identify automation excerpts that require laboratory or operator verification."""

from __future__ import annotations

import re
from collections.abc import Iterator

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
