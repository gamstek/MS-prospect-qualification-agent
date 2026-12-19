"""被拒网页候选 CSV 导出的离线单元测试。"""

from __future__ import annotations

import csv
import shutil
import sys
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness.domain import ToolObservation  # noqa: E402
from mca_harness.reporting.review_queue import (  # noqa: E402
    collect_rejected,
    write_rejected_candidates,
)

RUN_ID = "R-TEST-REJECTIONS"
HEADER = ["task_id", "source_id", "title", "url", "reason"]


@contextmanager
def _temp_reports_dir():
    """仓库内临时目录：沙箱环境的系统临时目录不可写，mkdtemp 的 0o700 目录也不可访问。"""
    path = ROOT / f".tmp-rejections-{uuid.uuid4().hex[:12]}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _observation(observation_id: str, task_id: str, created_at: str,
                 actual_params: dict) -> ToolObservation:
    return ToolObservation(
        observation_id=observation_id,
        run_id=RUN_ID,
        opportunity_id="O-001",
        task_id=task_id,
        tool="web_search",
        actual_params=actual_params,
        created_at=created_at,
    )


class _FakeStore:
    """只实现被测函数用到的最小接口。"""

    def __init__(self, observations: list[ToolObservation]) -> None:
        self.observations = list(observations)
        self.calls: list[tuple[str, str | None]] = []

    def list_observations(self, run_id: str,
                          opportunity_id: str | None = None) -> list[ToolObservation]:
        self.calls.append((run_id, opportunity_id))
        return list(self.observations)


def _sample_store() -> _FakeStore:
    """三个 observation（其中一个没有被拒记录）：排序需重排，且含跨观察的重复。"""
    late = _observation("OBS-LATE", "T-1", "2026-02-01T00:00:00Z", {
        "relevance_rejected": [
            {"title": "重复候选", "url": "https://dup.example/a",
             "reason": "target_name_missing"},
            {"title": "同链接不同原因", "url": "https://dup.example/a",
             "reason": "no_target_mention", "source_id": "S-01"},
        ],
    })
    no_rejected = _observation("OBS-NONE", "T-9", "2026-03-01T00:00:00Z", {})
    early = _observation("OBS-EARLY", "T-0", "2026-01-01T00:00:00Z", {
        "relevance_rejected": [
            # 与 late 的 (url, reason) 相同：保留最早出现的这一条。
            {"title": "重复候选（第二次）", "url": "https://dup.example/a",
             "reason": "target_name_missing"},
            {"title": "中文早期候选", "url": "https://early.example/b",
             "reason": "no_relevance"},
        ],
    })
    return _FakeStore([late, no_rejected, early])


class CollectRejectedTests(unittest.TestCase):
    def test_collects_records_in_order_and_dedupes(self):
        store = _sample_store()
        rows = collect_rejected(store, RUN_ID)
        self.assertEqual(store.calls, [(RUN_ID, None)])
        self.assertEqual(rows, [
            {"task_id": "T-0", "source_id": "", "title": "重复候选（第二次）",
             "url": "https://dup.example/a", "reason": "target_name_missing"},
            {"task_id": "T-0", "source_id": "", "title": "中文早期候选",
             "url": "https://early.example/b", "reason": "no_relevance"},
            {"task_id": "T-1", "source_id": "S-01", "title": "同链接不同原因",
             "url": "https://dup.example/a", "reason": "no_target_mention"},
        ])


class WriteRejectedCandidatesTests(unittest.TestCase):
    def test_writes_utf8_sig_csv_with_header_and_rows(self):
        with _temp_reports_dir() as tmp:
            path = write_rejected_candidates(_sample_store(), RUN_ID, tmp)
            self.assertEqual(path, Path(tmp) / "rejected_candidates.csv")
            self.assertTrue(path.is_file())
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "CSV 必须带 UTF-8 BOM")
            with open(path, encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[0], HEADER)
            self.assertEqual(len(rows), 4)  # 表头 + 3 条去重后的记录
            self.assertEqual(rows[2], ["T-0", "", "中文早期候选",
                                       "https://early.example/b", "no_relevance"])
            # 临时文件已在原子替换后清理，目录里只剩最终产物。
            self.assertEqual([item.name for item in Path(tmp).iterdir()],
                             ["rejected_candidates.csv"])

    def test_returns_none_and_writes_nothing_without_rejections(self):
        with _temp_reports_dir() as tmp:
            store = _FakeStore([_observation("OBS-1", "T-1", "2026-01-01T00:00:00Z",
                                            {"relevance_rejected": []})])
            self.assertIsNone(write_rejected_candidates(store, RUN_ID, tmp))
            self.assertFalse((Path(tmp) / "rejected_candidates.csv").exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
