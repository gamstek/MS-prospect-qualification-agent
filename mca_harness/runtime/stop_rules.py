"""停止条件的纯函数实现，便于单测与审计复算。

原先的"连续无新增事实"判定写在 runner 的轮末分支里，且等价于"第 1 轮起
任何一轮没有新增已核事实就停"。两个问题：

* ``stop_conditions.no_new_fact_rounds`` 从未被读取，配置形同虚设；
* 补查轮先产出的是候选线索（要等读原件才有事实），用"新增已核事实"当判据
  会把一次不理想的查询放大成整批提前停止。

这里把规则抽成无副作用的函数。学术机会另外跟踪评分锚点、阶段和可继续核实的实验或项目线索。
"""

from __future__ import annotations

from typing import NamedTuple

from ..academic_papers import PAPER_NEED_LEAD, paper_identity, paper_task_material, paper_task_priority


class AcademicProgress(NamedTuple):
    anchors: frozenset[tuple[str, int]]
    passed: frozenset[str]
    leads: frozenset[str]


def academic_progress(score, observations, cutoff: str | None = None) -> AcademicProgress:
    workflow = getattr(score, "business_workflow", None)
    qualification = getattr(score, "qualification", {})
    passed = {step for step in ("association", "intent", "need")
              if getattr(getattr(workflow, step, None), "status", None) == "passed"}
    if qualification.get("status") == "pass":
        passed.add("qualification")
    anchors = {(key, value.anchor)
               for key, value in getattr(score, "dimensions", {}).items()
               if value.anchor is not None}
    leads = set()
    for observation in observations:
        for item in observation.items:
            if cutoff and item.publish_date and item.publish_date > cutoff:
                continue
            ids = item.identifiers or {}
            priority = paper_task_priority(item) if ids.get("author_affiliation_status") == "matched" else 0
            if ((priority >= 2 or (priority == 1 and paper_task_material(item)))
                    and (ref := paper_identity(item))):
                leads.add(f"paper:{ref}")
            if ids.get("search_mode") == "academic_named_funding_program" and item.url:
                leads.add(f"funding:{item.url}")
        for lead in (observation.article_reading or {}).get("leads", ()):
            if lead.get("kind") in {"project_number", "instrument_model", "instrument_name", "testing_lab", "test_method"} and lead.get("value"):
                leads.add(f'{lead["kind"]}:{str(lead["value"]).casefold()}')
            if (lead.get("kind") == PAPER_NEED_LEAD and lead.get("value") and lead.get("verify_next")
                    and lead.get("document_id") in observation.document_ids):
                leads.add(f'{PAPER_NEED_LEAD}:{str(lead["value"]).casefold()}')
    return AcademicProgress(frozenset(anchors), frozenset(passed), frozenset(leads))


def academic_progress_delta(before: AcademicProgress, after: AcademicProgress) -> dict:
    earlier = dict(before.anchors)
    improved = sorted(key for key, anchor in after.anchors if anchor > earlier.get(key, -1))
    return {"improved_dimensions": improved, "passed_steps": sorted(after.passed - before.passed),
            "relevant_new_leads": len(after.leads - before.leads)}


def made_progress(*, accepted_delta: int, new_leads: int) -> bool:
    """本轮是否有进展：新增已核事实，或新出现的去重候选 URL。"""
    return accepted_delta > 0 or new_leads > 0


def stale_rounds_after(*, progress: bool, round_index: int, had_executions: bool,
                       stale_before: int, limit: int) -> int:
    """算出本轮结束后的"连续无进展轮数"。

    首轮（round_index=0）是基线轮，永远不计入连续计数；没有执行任何任务的
    轮次也不计入——那不是"没有新事实"，而是"没去查"。
    """
    if round_index < 1 or not had_executions:
        return 0 if progress else int(stale_before)
    return 0 if progress else int(stale_before) + 1


def reached_no_new_fact(stale_rounds: int, limit: int) -> bool:
    """连续无进展轮数是否达到配置上限。"""
    return int(stale_rounds) >= max(1, int(limit))


__all__ = ["made_progress", "reached_no_new_fact", "stale_rounds_after"]
