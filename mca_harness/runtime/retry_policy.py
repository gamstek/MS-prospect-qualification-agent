"""卡片失败分类与重试口径。

原实现把"卡"当一次性资源：一张卡只要有任务记录，就被 `check_action` 永久拒绝，
失败/零命中的观察只留在账本里，规划器下一步既看不到"这张卡为什么失败"，也没有
合法动作去重试它。结果是一张卡的空结果等价于永久失去一个证据维度。

这里把失败分成四类，各自对应不同处置：

* ``retry_same``      —— 调用异常、限流、超时：同一查询同一来源可原样再试；
* ``retry_new_query`` —— 零命中/无可核对记录：必须换查询词或换入口再试；
* ``switch_source``   —— 该来源拒绝或不适配：换来源，别在同一来源上耗；
* ``give_up``         —— 配额/授权/策略受限：本机会不再试该路径。

本模块只做纯函数判断，不读写账本，便于单测与审计复算。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

RETRY_SAME = "retry_same"
RETRY_NEW_QUERY = "retry_new_query"
SWITCH_SOURCE = "switch_source"
GIVE_UP = "give_up"

#: 这些 stop_reason 意味着该路径在配额/授权/策略上已经不可用，重试无意义。
_STRUCTURAL_STOPS = {
    "SEARCH_QUOTA_EXHAUSTED",
    "SEARCH_AUTH_REQUIRED",
    "P_POLICY_DENIED",
    "P_DEPENDENCY_UNMET",
    "S_ACCESS_BLOCKED",
    "SOURCE_CIRCUIT_OPEN",
    "OPEN_PAPER_NOT_FOUND",
}

_CERTIFICATE_HINT = "原件入口 HTTPS 证书校验失败。保留原标识，换经确认的独立官方入口。"


def certificate_failure(stop_reason: str, error: str) -> bool:
    """Read both the current certificate status and the diagnostic in older ledgers."""
    return (stop_reason == "TLS_CERTIFICATE_UNVERIFIED"
            or "CERTIFICATE_VERIFY_FAILED" in (error or "").upper())


def classify_failure(*, status: str, stop_reason: str = "", error: str = "",
                     items: int = 0, documents: int = 0) -> tuple[str, str]:
    """返回 ``(重试口径, 给规划器的提示)``；成功或无事可做时返回 ``("", "")``。"""
    value = str(status or "").lower()
    stop = str(stop_reason or "")
    if value in {"failed", "degraded", "blocked"} and certificate_failure(stop, error):
        return SWITCH_SOURCE, _CERTIFICATE_HINT
    if value == "failed":
        return RETRY_SAME, "上次调用异常，可原样重试一次"
    if value == "degraded":
        return RETRY_SAME, "上游限流/超时，可原样重试一次"
    if value == "blocked":
        if stop == "SEARCH_ADMISSION_DENIED":
            return SWITCH_SOURCE, "本地准入未通过，尚未发送，可尝试该卡的其他入口"
        if stop in _STRUCTURAL_STOPS:
            return GIVE_UP, "来源在配额/授权/策略上不可用，重试无意义，换来源或换卡"
        return SWITCH_SOURCE, "该来源拒绝访问，换来源"
    if value in {"empty", "unknown_empty"}:
        if stop == "OPEN_PAPER_NOT_FOUND":
            return RETRY_NEW_QUERY, "没有可唯一核对的全文记录，换入口（arXiv/出版社/PMC）"
        return RETRY_NEW_QUERY, "零命中：换查询词或换来源后重试"
    if value == "partial" and documents == 0 and items == 0:
        return RETRY_NEW_QUERY, "部分成功但没有可用条目，换查询后重试"
    if value == "ok" and documents == 0 and items == 0:
        return RETRY_NEW_QUERY, "无结果，换查询后重试"
    return "", ""


def attempts_by_card(tasks: Iterable[Any]) -> dict[str, int]:
    """每张卡已经发过几次（含失败、跳过）。"""
    counts: dict[str, int] = {}
    for task in tasks or ():
        card_id = str(getattr(task, "card_id", "") or "")
        if not card_id:
            continue
        counts[card_id] = counts.get(card_id, 0) + 1
    return counts


def unavailable_search_sources(
    refused_providers: frozenset[str], sources: Mapping[str, Mapping[str, Any]],
) -> set[str]:
    """Exclude provider-backed sources only after a confirmed transport refusal."""
    return {source for source, meta in sources.items() if meta.get("provider") in refused_providers}


def build_card_states(tasks: Sequence[Any], observations: Sequence[Any], *,
                      attempts_max: int, original_ids: set[str] | None = None) -> list[dict]:
    """给规划器的逐卡状态表：这张卡试过几次、上次为什么失败、还值不值得再试。"""
    latest: dict[str, tuple[Any, Any]] = {}
    usable: dict[str, bool] = {}
    by_task = {str(getattr(task, "task_id", "")): task for task in tasks}
    linked_reads: dict[str, list[Any]] = {}
    for observation in observations or ():
        task_id = str(getattr(observation, "task_id", "") or "")
        task = by_task.get(task_id)
        if task is None:
            continue
        if getattr(task, "tool", "") == "read_document":
            params = task.params or {}
            if origin := (params.get("evidence_followup_search_task_id") or params.get("search_task_id")
                          or params.get("article_search_task_id")):
                linked_reads.setdefault(origin, []).append(observation)
            continue
        card_id = str(getattr(task, "card_id", "") or "")
        if not card_id:
            continue
        latest[card_id] = (task, observation)
        status = str(getattr(getattr(observation, "status", ""), "value", "") or "")
        if status in {"ok", "partial"}:
            usable[card_id] = True
    counts = attempts_by_card(tasks)
    limit = max(1, int(attempts_max))
    states: list[dict] = []
    for card_id in sorted(counts):
        task, observation = latest.get(card_id, (None, None))
        attempts = counts[card_id]
        status = stop = ""
        items = documents = 0
        if observation is not None:
            status = str(getattr(getattr(observation, "status", ""), "value", "") or "")
            stop = str(getattr(observation, "stop_reason", "") or "")
            items = len(getattr(observation, "items", ()) or ())
            documents = len(getattr(observation, "document_ids", ()) or ())
        kind, hint = classify_failure(status=status, stop_reason=stop,
                                      error=str(getattr(observation, "error", "") or ""),
                                      items=items, documents=documents)
        reads = linked_reads.get(task.task_id, ()) if task is not None else ()
        missing_original = bool(reads and original_ids is not None and not any(
            original_ids.intersection(result.document_ids) for result in (*reads, observation)))
        if missing_original:
            stop = reads[-1].stop_reason or stop
            kind = SWITCH_SOURCE
            hint = (_CERTIFICATE_HINT if any(certificate_failure(read.stop_reason or "", read.error or "")
                                             for read in reads)
                    else "检索返回了候选，但回读未取得正文。保留原标识，换独立原件入口。")
        elif usable.get(card_id):
            kind, hint = "", ""
        if attempts >= limit and kind:
            kind, hint = GIVE_UP, f"已尝试 {attempts} 次（上限 {limit}），{hint}"
        states.append({
            "card_id": card_id,
            "attempts": attempts,
            "attempts_max": limit,
            "usable": bool(usable.get(card_id) and not missing_original),
            "last_status": status,
            "last_stop_reason": stop,
            "last_query": str(((getattr(task, "params", {}) or {}).get("query") or ""))[:160],
            "last_sources": list(getattr(observation, "per_source", {}) or getattr(task, "sources", ()) or ()),
            "retry": kind,
            "hint": hint,
        })
    return states


__all__ = [
    "GIVE_UP",
    "RETRY_NEW_QUERY",
    "RETRY_SAME",
    "SWITCH_SOURCE",
    "attempts_by_card",
    "build_card_states",
    "certificate_failure",
    "classify_failure",
]
