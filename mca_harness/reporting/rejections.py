"""把被相关性闸门拒绝的网页候选导出为 CSV，供人工复核与重读。"""

from __future__ import annotations

import csv
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import util

REJECTED_CSV_NAME = "rejected_candidates.csv"
REJECTED_CSV_HEADER = ("task_id", "source_id", "title", "url", "reason")


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def collect_rejected(store: Any, run_id: str) -> list[dict]:
    """按 created_at/task_id 排序遍历 observation，抽取并去重被拒候选记录。"""
    observations = list(store.list_observations(run_id))
    observations.sort(key=lambda observation: (
        _text(getattr(observation, "created_at", "")),
        _text(getattr(observation, "task_id", "")),
    ))
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for observation in observations:
        params = getattr(observation, "actual_params", None)
        if not isinstance(params, Mapping):
            continue
        rejected = params.get("relevance_rejected") or ()
        if not isinstance(rejected, (list, tuple)):
            continue
        for record in rejected:
            if not isinstance(record, Mapping):
                continue
            url = _text(record.get("url"))
            reason = _text(record.get("reason"))
            key = (url, reason)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "task_id": _text(getattr(observation, "task_id", "")),
                "source_id": _text(record.get("source_id")),
                "title": _text(record.get("title")),
                "url": url,
                "reason": reason,
            })
    return rows


def write_rejected_candidates(store: Any, run_id: str,
                              reports_dir: str | Path) -> Path | None:
    """写出带 BOM 的 UTF-8 CSV；无数据时不建文件并返回 None，临时文件原子替换。"""
    rows = collect_rejected(store, run_id)
    if not rows:
        return None
    directory = Path(reports_dir)
    util.ensure_dir(directory)
    target = directory / REJECTED_CSV_NAME
    tmp_path = target.with_name(target.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(REJECTED_CSV_HEADER))
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
