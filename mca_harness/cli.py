"""Command line interface.

    mca doctor
    mca fixtures
    mca ingest --input materials_talent_roster_更新版.xlsx --input 材料领域主要企业名单.xlsx \\
               --track auto --cutoff 2026-11-25 --run-id R-DEMO
    mca run --run-dir runs/R-DEMO --no-react --no-mcp --no-stream
    mca report --run-dir runs/R-DEMO
    mca export --run-dir runs/R-DEMO --out runs/R-DEMO/candidates.xlsx
    mca accept --suite acceptance -v
    mca mcp-probe

Everything is read-only against public sources; the default output is internal
research plus drafts, never outreach (policy.permissions.outreach is false).
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import __version__, app
from .env import load_dotenv
from .errors import InputError, McaError
from .run_lock import RunBusy, lock_run_dir
from .runtime.async_runtime import CancellationToken, RunCancelled
from .tools.web_search import provider_names


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    from .runtime.scheduling import PROFILES

    parser = argparse.ArgumentParser(
        prog="mca",
        description="材料领域潜在商业客户发掘 Agent/Harness（单进程 + SQLite 证据账本）",
    )
    parser.add_argument("--version", action="version", version=f"mca {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="检查配置、账本、夹具与可选依赖")
    p_doctor.add_argument("--json", action="store_true", help="输出 JSON（默认即 JSON）")

    p_web = sub.add_parser("web-search-probe", help="探测公开网页搜索（不写账本）")
    p_web.add_argument("--provider", default="bocha", choices=provider_names())
    p_web.add_argument("--query", required=True)
    p_web.add_argument("--count", type=int, default=10)

    p_paper = sub.add_parser("paper-read", help="按 DOI、arXiv 编号或公开链接直读单份论文")
    p_paper.add_argument("--paper", required=True, help="DOI、arXiv 编号或公开原件链接")
    p_paper.add_argument("--offline", action="store_true", help="只显示原件路由，零网络请求")

    p_bench = sub.add_parser("llm-benchmark", help="比较候选模型的延迟与 JSON 合法率，选出更快的 planner 模型")
    p_bench.add_argument("--models", default=None,
                         help="逗号分隔的候选模型 ID；默认读 MCA_LLM_MODEL_CANDIDATES，否则当前模型")
    p_bench.add_argument("--runs", type=int, default=1, help="每个模型重复次数（1–5）")

    sub.add_parser("fixtures", help="列出离线回放的公开记录夹具")

    p_ingest = sub.add_parser("ingest", help="受理名单并冻结批次规则")
    p_ingest.add_argument("--input", action="append", default=[], help="名单文件（xlsx/csv），可重复")
    p_ingest.add_argument("--text-file", help="粘贴名单的 UTF-8 文本文件")
    p_ingest.add_argument("--text", help="直接传入粘贴名单文本")
    p_ingest.add_argument("--track", default="auto",
                          choices=["auto", "academic", "industry", "both"])
    p_ingest.add_argument("--cutoff", help="研究截止日（含当日），默认取受理时的上海日期")
    p_ingest.add_argument("--material-scope", nargs="*", default=[],
                          help="材料方向；留空表示待确认")
    p_ingest.add_argument("--run-id", help="批次 ID（默认按时间与输入摘要生成）")
    p_ingest.add_argument("--run-name", help="批次目录名（不改变批次 ID，重名时追加序号）")
    p_ingest.add_argument("--out", help="批次根目录（默认 runs/）")
    p_ingest.add_argument("--seed", type=int, help="抽样随机种子")
    p_ingest.add_argument("--first-check", type=int, help="大批量首查对象数")
    p_ingest.add_argument("--max-objects", type=int, help="只保留前 N 个有效对象（小批试验）")
    p_ingest.add_argument(
        "--no-sampling", action="store_true",
        help="关闭首批抽样，全部有效对象进入首轮（默认阈值见 batch.large_batch_threshold）",
    )

    p_run = sub.add_parser("run", help="执行检索、核验与冻结")
    p_run.add_argument("--run-dir", required=True)
    p_run.add_argument("--live", action="store_true", help="允许调用只读公开在线来源（默认离线回放）")
    p_run.add_argument("--resume", action="store_true", help="从最后检查点续跑")
    p_run.add_argument("--max-opportunities", type=int)
    p_run.add_argument("--llm", action="store_true", help="使用 MCA_LLM_* 配置的模型规划器（非 ReAct，仅 --no-react 时使用）")
    p_run.add_argument("--mcp", dest="mcp", action="store_true", default=None,
                       help="同时让 OpenAlex 与 Crossref 走论文检索 MCP（仅 --live）")
    p_run.add_argument("--no-mcp", dest="mcp", action="store_false",
                       help="关闭论文检索 MCP；在线学术批次默认启用内置 Google Scholar 和 arXiv 通道")
    p_run.add_argument("--react", dest="react", action="store_true", default=None,
                       help="强制启用受控 ReAct（默认由 thresholds.agent.react_enabled 决定；需 MCA_LLM_*）")
    p_run.add_argument("--no-react", dest="react", action="store_false",
                       help="本批关闭 ReAct，回退启发式；可与 --llm 组合使用普通 LLM planner")
    p_run.add_argument("--read-ranking", choices=("baseline", "rules"),
                       help="普通回读排序。rules 启用同主体和缺口排序试验，默认 baseline")
    p_run.add_argument("--academic-engine", choices=("native", "langgraph"),
                       help="学术对象编排引擎。首次运行时选择，默认 native")
    p_run.add_argument("--react-planning-output", choices=("json", "structured"),
                       help="ReAct 规划输出格式。首次运行时选择，默认 json")
    p_run.add_argument("--scheduling", choices=PROFILES,
                       help="首次运行选择编排试验模式，续跑沿用冻结设置")
    p_run.add_argument("--progress", dest="progress", action="store_true", default=None,
                       help="强制在 stderr 打印实时进度（默认交互终端自动开启）")
    p_run.add_argument("--no-progress", dest="progress", action="store_false",
                       help="关闭实时进度输出")
    stream_flags = p_run.add_mutually_exclusive_group()
    stream_flags.add_argument("--stream", dest="stream_model", action="store_true", default=None,
                              help="使用模型流式响应，配合 --progress 显示接收进度")
    stream_flags.add_argument("--no-stream", dest="stream_model", action="store_false",
                              help="使用普通 JSON 响应")
    p_run.add_argument("--no-report", dest="auto_report", action="store_false",
                       default=True, help="跳过运行结束后的报告生成与发布校验")

    p_report = sub.add_parser("report", help="从冻结快照生成中文研究报告与工作簿")
    p_report.add_argument("--run-dir", required=True)
    p_report.add_argument("--no-strict", action="store_true", help="允许带可追溯性告警出报告")

    p_export = sub.add_parser("export", help="只导出候选工作簿")
    p_export.add_argument("--run-dir", required=True)
    p_export.add_argument("--out", required=True)

    p_prune = sub.add_parser("prune", help="检查或执行超过留存期的正文快照清理")
    p_prune.add_argument("--run-dir", required=True)
    p_prune.add_argument("--apply", action="store_true", help="真正删除正文快照（默认只检查）")

    p_metrics = sub.add_parser("metrics", help="计算可复核的结构性指标")
    p_metrics.add_argument("--run-dir", required=True)

    p_journal = sub.add_parser("journal", help="导出结构化运行日志（JSONL）")
    p_journal.add_argument("--run-dir", required=True)
    p_journal.add_argument("--out", default=None)

    p_review = sub.add_parser("resolve-conflict", help="人工裁决一条冲突并重算受影响机会")
    p_review.add_argument("--run-dir", required=True)
    p_review.add_argument("--conflict-id", required=True)
    p_review.add_argument("--keep", action="append", default=[], help="保留的 claim_id，可重复")
    p_review.add_argument("--reviewer", required=True)
    p_review.add_argument("--reason", required=True)

    p_accept = sub.add_parser("accept", help="运行验收测试套件")
    p_accept.add_argument("--suite", default="acceptance",
                          help="acceptance / 具体模块名 / all")
    p_accept.add_argument("-v", "--verbose", action="store_true")

    p_mcp = sub.add_parser("mcp-probe", help="用 MCP stdio 客户端探测 paper-search 工具清单")
    p_mcp.add_argument("--command", dest="mcp_command",
                       help="指定外部启动命令以替换项目内置的 MCP")
    p_mcp.add_argument("--timeout", type=float, default=30.0)
    return parser


def _error_payload(exc: Exception) -> dict:
    if isinstance(exc, McaError):
        return exc.to_dict()
    from .util import public_event_text
    return {"code": "E_UNEXPECTED", "message": public_event_text(f"{type(exc).__name__}: {exc}", 300)}


@contextmanager
def _cli_cancellation() -> Iterator[CancellationToken]:
    token = CancellationToken()
    old_handler = None
    try:
        try:
            old_handler = signal.signal(signal.SIGINT, lambda *_: token.cancel("SIGINT"))
        except ValueError:  # main() may be embedded in a non-main thread.
            pass
        yield token
    finally:
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)


def _run_command(args: argparse.Namespace, cancel_token: CancellationToken) -> int:
    from .events import EventBus
    from .printer import StdoutPrinter

    show_progress = args.progress if args.progress is not None else sys.stderr.isatty()
    bus = EventBus() if show_progress else None
    printer = StdoutPrinter(bus) if bus is not None else None
    result: dict = {}
    exit_code = 0
    try:
        with lock_run_dir(args.run_dir):
            try:
                if printer is not None:
                    printer.start()
                result = app.run_batch(
                    args.run_dir, offline=not args.live, resume=args.resume,
                    max_opportunities=args.max_opportunities,
                    use_llm=args.llm, use_react=args.react, use_mcp=args.mcp,
                    stream_model=args.stream_model, read_ranking=args.read_ranking,
                    academic_engine=args.academic_engine,
                    react_planning_output=args.react_planning_output,
                    **({"scheduling_profile": args.scheduling} if args.scheduling else {}),
                    event_bus=bus, cancel_token=cancel_token)
            finally:
                if printer is not None:
                    printer.detach()
                    printer.flush()

            if result.get("cancelled"):
                raise RunCancelled(result.get("cancel_reason") or cancel_token.reason)
            cancel_token.check()
            if args.auto_report:
                if printer is not None:
                    printer.write_status("报告", "生成并校验发布（详细版由智谱撰写）")
                    printer.flush()
                try:
                    rendered = app.generate_reports(args.run_dir, cancel_token=cancel_token)
                    files = rendered.get("files", {})
                    result["auto_report"] = {
                        "reports_dir": rendered.get("reports_dir"), "files": files,
                        "report_md": files.get("report"), "validation": rendered["manifest"]["validation"],
                    }
                except RunCancelled:
                    raise
                except Exception as exc:
                    result["auto_report"] = {"error": _error_payload(exc)}
    except RunCancelled as exc:
        result.update(status="cancelled", cancelled=True, cancel_reason=exc.reason)
    except Exception as exc:
        result.update(status="failed", error=_error_payload(exc))
        exit_code = 2 if isinstance(exc, InputError) else 1
        if isinstance(exc, RunBusy) and printer is None:
            print(exc.message, file=sys.stderr)

    if result.get("cancelled"):
        exit_code = 130
        if printer is not None:
            printer.write_status("正在停止", "已结束当前调用")
            printer.write_status("已取消", "本次未自动发布报告，可用 --resume 续跑")
    elif "error" in result:
        if printer is not None:
            printer.write_status("运行失败", result["error"]["message"])
    else:
        exit_code = 1 if result.get("failed_opportunities") else 0
        report = result.get("auto_report")
        if report is None:
            if printer is not None:
                printer.write_status("报告", "已跳过（--no-report）")
        elif not report.get("error") and report.get("validation", {}).get("ok") is True:
            if printer is not None:
                printer.write_status("报告已发布", "校验通过")
                if report.get("report_md"):
                    printer.write_status("详细报告", report["report_md"])
        else:
            exit_code = 1
            if printer is not None:
                printer.write_status("报告失败", report.get("error", {}).get("message") or "发布校验未通过")
        if printer is not None:
            printer.write_status("运行结束", f"研究状态：{result['status']} ｜ 退出码 {exit_code}")
    result["exit_code"] = exit_code
    if printer is not None:
        printer.stop()
    _print(result)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            _print(app.doctor())
            return 0
        if args.command == "paper-read":
            from .paper_read import read_known_paper

            result = read_known_paper(args.paper, app.load_rules(), offline=args.offline)
            _print(result)
            return 0 if result["status"] in {"ok", "partial", "preview"} else 1
        if args.command == "web-search-probe":
            from .tools.web_search import SearchError, make_provider
            try:
                provider = make_provider(args.provider)
                hits = provider.search(args.query, count=args.count)
            except SearchError as exc:
                print(json.dumps({"ok": False, "provider": exc.provider or args.provider,
                                  "error": str(exc), "status": exc.status},
                                 ensure_ascii=False, indent=2), file=sys.stderr)
                return 2
            _print({"ok": True, "provider": provider.name, "query": args.query,
                    "count": len(hits), "hits": [hit.to_dict() for hit in hits]})
            return 0
        if args.command == "llm-benchmark":
            import os
            from .runtime.llm_probe import probe_models
            from .runtime.planner import LlmConfig
            config = LlmConfig.from_env()
            if config is None:
                print(json.dumps({"error": {"code": "E_LLM_CONFIG",
                                            "message": "MCA_LLM_BASE_URL / MCA_LLM_MODEL 未配置"}},
                                 ensure_ascii=False, indent=2), file=sys.stderr)
                return 2
            raw = args.models or os.environ.get("MCA_LLM_MODEL_CANDIDATES", "")
            models = [m.strip() for m in raw.split(",") if m.strip()]
            _print(probe_models(config, models or [config.model], runs=args.runs))
            return 0
        if args.command == "fixtures":
            _print({"fixtures": app.list_fixtures()})
            return 0
        if args.command == "ingest":
            text = args.text
            if args.text_file:
                text = Path(args.text_file).read_text(encoding="utf-8")
            inputs = list(args.input)
            if not inputs and not text:
                parser.error("ingest 需要 --input 或 --text/--text-file")
            result = app.create_run(
                inputs=inputs, text=text, track=args.track, cutoff=args.cutoff,
                material_scope=args.material_scope, run_id=args.run_id, out_dir=args.out,
                run_name=args.run_name, seed=args.seed, sampling_enabled=not args.no_sampling,
                first_check=args.first_check, max_objects=args.max_objects)
            _print(result)
            return 0
        if args.command == "run":
            with _cli_cancellation() as token:
                return _run_command(args, token)
        if args.command == "report":
            with _cli_cancellation() as token:
                try:
                    with lock_run_dir(args.run_dir):
                        result = app.generate_reports(args.run_dir, strict=not args.no_strict,
                                                      cancel_token=token)
                except RunBusy as exc:
                    print(exc.message, file=sys.stderr)
                    _print({"status": "failed", "error": exc.to_dict(), "exit_code": 1})
                    return 1
                except RunCancelled as exc:
                    print("已取消 · 本次未发布报告", file=sys.stderr)
                    _print({"status": "cancelled", "cancelled": True,
                            "cancel_reason": exc.reason, "exit_code": 130})
                    return 130
                _print(result)
                return 0
        if args.command == "export":
            path = app.export_workbook(args.run_dir, args.out)
            _print({"workbook": path})
            return 0
        if args.command == "prune":
            _print(app.prune_run(args.run_dir, apply=args.apply))
            return 0
        if args.command == "metrics":
            _print(app.compute_metrics(args.run_dir))
            return 0
        if args.command == "journal":
            _print(app.export_journal(args.run_dir, args.out))
            return 0
        if args.command == "resolve-conflict":
            _print(app.resolve_conflict(args.run_dir, conflict_id=args.conflict_id,
                                        keep_claim_ids=args.keep, reviewer=args.reviewer,
                                        reason=args.reason))
            return 0
        if args.command == "accept":
            result = app.run_acceptance(args.suite, verbose=args.verbose)
            _print(result)
            return 0 if result["ok"] else 1
        if args.command == "mcp-probe":
            from .tools.connectors.paper_mcp import parse_mcp_command

            _print(app.mcp_probe(parse_mcp_command(args.mcp_command), timeout=args.timeout))
            return 0
    except McaError as exc:
        print(json.dumps({"error": exc.to_dict()}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2 if isinstance(exc, InputError) else 1
    except Exception as exc:  # pragma: no cover - unexpected failure surface
        print(json.dumps({"error": {"code": "E_UNEXPECTED", "message": str(exc)}},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    parser.error("unknown command")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
