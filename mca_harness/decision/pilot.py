"""Evidence-based pilot boundaries for research and industrial laboratories."""

from __future__ import annotations

import re
from typing import Any, Sequence

from .. import util
from ..academic_papers import COOPERATIVE_PAPER_TASK_REASON
from ..domain import Claim, ClaimStatus, Dimension, Opportunity, OpportunityScore, PilotPlan, Support, Track, WindowStatus


#: 业务设计 §6 interface four layers: (display label, judgment key).
INTERFACE_LAYERS: tuple[tuple[str, str], ...] = (
    ("第一层 结果读取", "INT-L1-RESULT"),
    ("第二层 状态查询", "INT-L2-STATUS"),
    ("第三层 工作流下发", "INT-L3-COMMAND"),
    ("第四层 物理载具与联锁", "INT-L4-PHYSICAL"),
)

BOTTLENECK_FACTS = {"pain.bottleneck_located", "pain.baseline_deadline_impact_owner"}
MATERIAL_TASK_FACTS = {"direction.material_method_task", "direction.in_period_batch_task"}


_PILOT_PROCESSES = (
    ("报告解析与签核", r"签核|签批|报告审核|审批报告|报告退回|回填|回写|解析.{0,5}报告",
     "用获准的脱敏结果文件验证元数据校验和人工签核，回写另核接口与授权",
     "采集测量完成到合格报告可用的中位/P90时长，另记审核退回和签核人工分钟"),
    ("样品交接", r"送样|交接|样品.{0,4}登记|登记.{0,4}错配|跨楼.{0,4}转运|载具.{0,4}错配",
     "用一类样品验证条码、载具和交接责任，跨区搬运另核场地与收益",
     "采集制备完成到送达的中位/P90时长、交接错配数及唯一ID关联成功率"),
    ("制样与前处理", r"制样|前处理|分装|液体.{0,4}移取|混匀|称量|脱气|清洗",
     "先人工核对一种样品的制备方法、清洗和异常处理，再验证一项制样操作",
     "按独立制备样品采集制样中位/P90时长、人工分钟和返工批数"),
    ("候机与测量", r"候机|上机等待|仪器排队|仪器占用|复测|返测|测量耗时|扫描耗时|测试通道",
     "先区分候机与仪器运行，再对一种样品验证进样或授权的结果导出",
     "分别采集送达到仪器开始、开始到测量完成的时长，并记录返测批数和测试批数"),
)
_INDUSTRY_PROCESS_TERMS = {
    "报告解析与签核": r"批次放行.{0,8}(?:积压|等待|延迟|耗时)|质检报告.{0,8}(?:复核|审批|审核)",
    "样品交接": r"收样.{0,6}(?:登记|错配|积压)|留样.{0,6}(?:追溯|登记|错配)|样品.{0,6}(?:丢失|追溯)",
    "制样与前处理": r"小试配料|配方.{0,6}(?:配料|称配)|中试称配",
    "候机与测量": r"(?:批次质检|质检通道|来料检验|质量检验).{0,8}(?:排队|等待|积压|耗时|延迟)",
}

_PILOT_MEASUREMENT_PENDING = "对同类独立样品采集制备完成、送达、仪器开始、测量完成和合格报告可用五个时间点，另计重复读数"
_PILOT_MANUAL_TAKEOVER = "保留原手工交接和审核路径。样品 ID、方法版本或结果对应异常时，由责任人接管并保留记录"
_PILOT_SAFETY_STOP = "授权、联锁、样品追溯或质量基线无法确认时停止扩大范围"


def build_pilot_plan(
    opportunity: Opportunity, claims: Sequence[Claim], score: OpportunityScore | None, *,
    intent_scope: str | None = None,
) -> PilotPlan:
    """Use only supported facts from this opportunity for the pilot boundary."""
    accepted = sorted(
        (claim for claim in claims if claim.opportunity_id == opportunity.opportunity_id
         and claim.status == ClaimStatus.ACCEPTED),
        key=lambda claim: claim.claim_id,
    )
    industry = opportunity.track == Track.INDUSTRY and intent_scope is not None
    aliases = opportunity.unit_aliases if industry else ()
    execution_units = {name for unit in (opportunity.execution_unit, *aliases)
                       if (name := util.norm_for_match(unit or ""))}
    scoped = [claim for claim in accepted if claim.support == Support.SUPPORT and claim.claim_scope == "unit"
              and util.norm_for_match(claim.applicable_unit or "") in execution_units]
    bottlenecks = [claim for claim in matching_claims(scoped, score, Dimension.PAIN)
                   if claim.fact_class in BOTTLENECK_FACTS]
    processes = []
    for process, pattern, action, metric in _PILOT_PROCESSES:
        if industry:
            pattern = f"{pattern}|{_INDUSTRY_PROCESS_TERMS[process]}"
        if any(re.search(pattern, claim.quote) for claim in bottlenecks):
            processes.append((process, pattern, action, metric))
    ban_refs = tuple(claim.claim_id for claim in accepted if claim.judgment_key == "COM-BLOCKED")
    if (opportunity.window_status.closed or opportunity.window_status == WindowStatus.CLOSED_PENDING_RESULT
            or ban_refs):
        return PilotPlan("桌面核查/人工流程", "无开放试点范围", "留存原件和状态供内部复核",
                          "无／不适用", "无／不适用", "已关闭窗口或禁联项停止推进该机会", ban_refs)
    if len(processes) != 1:
        process = "多个受阻工序待比较" if processes else "实际受阻工序待核"
        return PilotPlan("桌面核查/人工流程", process, "先核实实物样品、执行单元与受阻工序",
                          _PILOT_MEASUREMENT_PENDING, _PILOT_MANUAL_TAKEOVER, _PILOT_SAFETY_STOP,
                          tuple(claim.claim_id for claim in bottlenecks))

    process, pattern, action, metric = processes[0]
    dims = score_dimensions(score) if score is not None else {}
    integration = dims.get(Dimension.INTEGRATION.value)
    compliance = dims.get(Dimension.COMPLIANCE.value)
    task = next((claim for claim in matching_claims(scoped, score, Dimension.DIRECTION)
                 if claim.fact_class in MATERIAL_TASK_FACTS
                 and COOPERATIVE_PAPER_TASK_REASON not in claim.reasons), None)
    ids = [claim.claim_id for claim in bottlenecks if re.search(pattern, claim.quote)]
    if task is not None:
        ids.append(task.claim_id)
    keys = {claim.judgment_key: claim for claim in scoped}
    if (task is None or (getattr(integration, "anchor", None) or 0) < 3
            or (getattr(compliance, "anchor", None) or 0) < 3):
        return PilotPlan("桌面核查/人工流程", process, action + "，目前仅讨论桌面验证",
                          metric, _PILOT_MANUAL_TAKEOVER, _PILOT_SAFETY_STOP, tuple(ids))

    scoped_ids = {claim.claim_id for claim in scoped}
    if (not integration.claim_ids or not compliance.claim_ids
            or not set(integration.claim_ids + compliance.claim_ids) <= scoped_ids):
        return PilotPlan("桌面核查/人工流程", process, action + "，先复核客户侧集成与安全证据的归属",
                          metric, _PILOT_MANUAL_TAKEOVER, _PILOT_SAFETY_STOP, tuple(ids))

    ids.extend(integration.claim_ids + compliance.claim_ids)
    if industry:
        level = "单环节" if process in {"报告解析与签核", "样品交接"} else "单机"
        action += "。范围限一类样品和一个已核实工序"
    else:
        level = "单机"
        action += "。范围限一类样品和一个仪器环节"
    module_levels = getattr(integration, "required_module_levels", {}) or {}
    declared_modules = {module.name for module in getattr(opportunity, "required_modules", ()) or ()}
    if (intent_scope in (None, "实验岛", "全闭环")
            and len(declared_modules) >= 2 and declared_modules == set(module_levels)
            and integration.anchor >= 4 and all(value is not None and value >= 4 for value in module_levels.values())
            and {"INT-L2-STATUS", "INT-L4-PHYSICAL"} <= keys.keys()):
        level = "实验岛"
        action = "围绕已核瓶颈联调已登记的必需模块，验证任务状态、载具交接和故障回退"
        ids.extend(keys[key].claim_id for key in ("INT-L2-STATUS", "INT-L4-PHYSICAL"))
        control_chain = {"AUT-TRACEABLE", "COM-CONTROLS"} | {key for _, key in INTERFACE_LAYERS}
        trace = keys.get("AUT-TRACEABLE")
        if (intent_scope in (None, "全闭环") and control_chain <= keys.keys()
                and integration.anchor == 5 and compliance.anchor == 5
                and all(value == 5 for value in module_levels.values())
                and trace is not None and all(re.search(pattern, trace.quote) for pattern in (
                    r"(?:实验岛|实验平台).{0,12}稳定运行", r"配方.{0,12}(?:性能|有效)标签", r"人工(?:批准|审批)",
                    r"停止(?:规则|条件)",
                ))):
            level = "闭环只读验证"
            action = "在既有稳定实验岛用离线数据验证算法建议、人工批准与停止规则，执行范围另行复核"
            ids.extend(keys[key].claim_id for key in sorted(control_chain))
    return PilotPlan(level, process, action, metric, _PILOT_MANUAL_TAKEOVER,
                      _PILOT_SAFETY_STOP, tuple(util.distinct_ordered(ids)))


def matching_claims(claims: Sequence[Claim], score: OpportunityScore | None,
                     dimension: Dimension) -> list[Claim]:
    dim_score = score_dimensions(score).get(dimension.value) if score is not None else None
    basis = set(dim_score.claim_ids) if dim_score is not None else None
    return sorted(
        (claim for claim in claims if claim.dimension == dimension
         and (basis is None or claim.claim_id in basis)),
        key=lambda claim: (-(claim.validated_anchor or 0), claim.claim_id),
    )


def score_dimensions(score: OpportunityScore) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, dim_score in dict(getattr(score, "dimensions", {}) or {}).items():
        dimension = getattr(dim_score, "dimension", None)
        name = str(getattr(dimension, 'value', dimension)) if dimension is not None else str(key)
        out[str(name)] = dim_score
    return out

