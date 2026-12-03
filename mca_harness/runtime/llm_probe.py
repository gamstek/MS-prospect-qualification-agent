"""Offline-safe model benchmark for choosing the faster planner model.

The benchmark sends the same compact planner-style JSON request to each configured
model, measures wall latency, checks that the response parses as JSON, and reports
the fastest model that produced at least one valid response.  It does not write
the ledger and never prints the API key.
"""

from __future__ import annotations

import dataclasses
import json
import statistics
import time
from typing import Iterable, Sequence

from ..tools.async_http import AsyncHttpClient, AsyncHttpError
from .async_runtime import AsyncRuntime
from .planner import LlmConfig, _extract_json

_PROBE_SYSTEM = """你是材料客户发掘研究流程中的规划角色。只输出严格 JSON，不要 Markdown、不要解释。
返回格式：{"actions":[{"action":"finish","stop_reason":"S_REVIEWABLE"}]}
"""


def _probe_user() -> str:
    return json.dumps({
        "opportunity": {"track": "academic", "buyer": "示例大学", "cutoff": "2026-11-25"},
        "stage": "planning",
        "available_cards": ["Q01", "Q02"],
        "gaps": ["窗口未知"],
        "budget": {"rounds_remaining": 2, "requests_remaining": 20},
    }, ensure_ascii=False)


def _payload(config: LlmConfig, *, system: str, user: str) -> dict:
    payload = {
        "model": config.model,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "stream": False,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    if config.top_p is not None:
        payload["top_p"] = config.top_p
    return payload


async def _one_call(client: AsyncHttpClient, config: LlmConfig, *,
                    system: str, user: str) -> dict:
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    url = config.base_url.rstrip("/") + "/chat/completions"
    started = time.perf_counter()
    try:
        response = await client.post_json(
            url, _payload(config, system=system, user=user),
            headers=headers, timeout=config.timeout)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        body = response.json()
        content = ""
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            pass
        valid = False
        parsed = None
        try:
            parsed = _extract_json(content)
            valid = isinstance(parsed, dict)
        except Exception:
            valid = False
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "http_status": response.status,
            "valid_json": valid,
            "parsed": parsed,
            "usage": body.get("usage") if isinstance(body, dict) else None,
            "error": "",
        }
    except (AsyncHttpError, TimeoutError, OSError) as exc:
        return {
            "ok": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "http_status": getattr(exc, "status", None),
            "valid_json": False,
            "parsed": None,
            "usage": None,
            "error": str(exc)[:300],
        }
    except Exception as exc:  # pragma: no cover - defensive transport surface
        return {
            "ok": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "http_status": None,
            "valid_json": False,
            "parsed": None,
            "usage": None,
            "error": f"{type(exc).__name__}: {str(exc)[:240]}",
        }


def probe_models(config: LlmConfig, models: Iterable[str], *, runs: int = 1,
                 system: str = _PROBE_SYSTEM,
                 user: str | None = None) -> dict:
    """Benchmark candidate models; return per-model aggregates + fastest choice."""
    names = []
    for name in models:
        name = str(name).strip()
        if name and name not in names:
            names.append(name)
    runs = max(1, min(int(runs), 5))
    if not names:
        names = [config.model]
    user = user or _probe_user()
    runtime = AsyncRuntime("mca-llm-benchmark").start()
    client = AsyncHttpClient(max_body_bytes=config.max_response_bytes)
    results: list[dict] = []
    try:
        for model in names:
            cfg = dataclasses.replace(config, model=model)
            samples = []
            for _ in range(runs):
                samples.append(runtime.run(
                    _one_call(client, cfg, system=system, user=user),
                    timeout=cfg.timeout + 2, token=None))
            latencies = [s["latency_ms"] for s in samples if s.get("ok")]
            valid_count = sum(1 for s in samples if s.get("valid_json"))
            errors = [s["error"] for s in samples if s.get("error")]
            results.append({
                "model": model,
                "runs": runs,
                "ok": bool(latencies),
                "valid_responses": valid_count,
                "latency_ms_median": round(statistics.median(latencies), 1) if latencies else None,
                "latency_ms_samples": latencies,
                "errors": errors[:3],
                "samples": samples,
            })
    finally:
        runtime.close()

    usable = [r for r in results if r["ok"] and r["valid_responses"] > 0]
    if usable:
        fastest = min(usable, key=lambda r: r["latency_ms_median"] or 10**9)
    else:
        successful = [r for r in results if r["ok"]]
        fastest = min(successful, key=lambda r: r["latency_ms_median"] or 10**9) if successful else None
    return {
        "models": results,
        "fastest": fastest,
        "recommended_model": fastest["model"] if fastest else None,
        "note": "按中位延迟选择；要求至少一次合法 JSON。结果只用于选型，不写入账本。",
    }


__all__ = ["probe_models"]
