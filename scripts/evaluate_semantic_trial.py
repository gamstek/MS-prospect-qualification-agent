"""Synthetic, read-only demo. Run python -B -m scripts.evaluate_semantic_trial."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from mca_harness.config import load_config
from mca_harness.domain import (
    DIMENSIONS,
    DimensionScore,
    Entity,
    Opportunity,
    OpportunityScore,
    Track,
)
from mca_harness.reporting.information_types import InformationProfile, ReviewLead
from mca_harness.reporting.semantic_trial import build_semantic_trial, evaluate_semantic_trial


def demo() -> dict[str, Any]:
    """Use one bounded synthetic prompt for a fixed reply and two negative controls."""
    config = load_config(Path(__file__).resolve().parents[1] / "config")
    cutoff = date(2026, 11, 25)
    entity = Entity("subject", "synthetic", Track.INDUSTRY, "甲方虚拟机构")
    opp = Opportunity("scope", "synthetic", "subject", entity.track, "虚拟单元", "制样")
    score = OpportunityScore(
        "frozen",
        opp.run_id,
        opp.opportunity_id,
        entity.track,
        {d.value: DimensionScore(d) for d in DIMENSIONS},
    )
    texts = (
        "实验室负责粉体试样制备和电镜表征",
        "测试部样品排队。该队列平均等待3天。",
        "研发中心获批实验设备预算40万元",
        "测试部已上线LIMS管理样品编号、仪器状态、数据回传和维护责任",
        "本单位拟建检测中心",
        "实验室完成样品制备和送样，测试后通过接口协议数据回传",
        "实验室实施质量管理体系",
    )
    leads = tuple(
        ReviewLead(
            dim,
            1,
            text,
            f"第{i}段",
            "合成",
            "复查",
            "全文",
            document_id="synthetic-doc",
            date="2026-09-01",
        )
        for i, (dim, text) in enumerate(zip(DIMENSIONS, texts, strict=True), 1)
    )
    profile = InformationProfile(opp.opportunity_id, dict.fromkeys(DIMENSIONS, 1), 100, "", leads)
    trial = build_semantic_trial(
        config, entity, opp, profile, score, claims={}, conflicts=set(), cutoff=cutoff
    )
    prompt = trial.prompt()
    axes = prompt["axes"]
    fixed = {
        "direction": (3, "制样任务和电镜方法均明确。", "批量要求不明。", "查任务书。"),
        "pain": (
            4,
            "首句定位样品排队，后句回指该队列并给出平均等待时长。",
            "统计周期与样本量不明。",
            "核对送样、上机时间戳及统计口径。",
        ),
        "purchasing_power": (4, "设备预算有归属和金额。", "余额待核。", "查经费台账。"),
        "automation": (5, "系统已上线，追溯字段齐全。", "运行情况待核。", "抽查记录。"),
        "willingness": (2, "有拟建计划。", "尚无立项文件。", "查审批进度。"),
        "integration": (3, "客户侧有送样及回传流程。", "缺设备表。", "核验双方接口。"),
        "compliance": (1, "仅提到体系。", "未说明数据权限。", "查授权范围。"),
    }
    responses = {
        key: {
            "estimate": value,
            "evidence": axes[key]["evidence"],
            "reason": reason,
            "doubt": doubt,
            "next_step": step,
        }
        for key, (value, reason, doubt, step) in fixed.items()
    }
    invalid = {
        "integration": {**responses["integration"], "estimate": 5},
        "direction": {**responses["direction"], "evidence": axes["pain"]["evidence"]},
    }
    controls = evaluate_semantic_trial(trial, {"case": trial.case, "answers": invalid})
    return {
        "dataset": "synthetic",
        "config_digest": config.digest,
        "cutoff": cutoff.isoformat(),
        "prompt": prompt,
        "result": evaluate_semantic_trial(trial, {"case": trial.case, "answers": responses}),
        "negative_controls": {key: controls["axes"][key] for key in invalid},
    }


if __name__ == "__main__":
    json.dump(demo(), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
