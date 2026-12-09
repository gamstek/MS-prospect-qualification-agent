"""CLI and application-service smoke tests (Lead-owned).

These stay fully offline: they exercise argument parsing, configuration
discovery, fixture listing and the frozen-snapshot reporting gate without
calling any network source.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from mca_harness import app
from mca_harness.cli import build_parser, main
from mca_harness.errors import ContractError
from tests.report_stub import offline_report_writer

ROOT = Path(__file__).resolve().parent.parent


class ParserTests(unittest.TestCase):
    def test_mcp_probe_command_option_does_not_shadow_subcommand(self):
        args = build_parser().parse_args(["mcp-probe", "--command", "python -m x"])
        self.assertEqual(args.command, "mcp-probe")
        self.assertEqual(args.mcp_command, "python -m x")

    def test_ingest_accepts_multiple_inputs(self):
        args = build_parser().parse_args([
            "ingest", "--input", "a.xlsx", "--input", "b.xlsx",
            "--track", "auto", "--cutoff", "2026-11-25",
        ])
        self.assertEqual(args.input, ["a.xlsx", "b.xlsx"])
        self.assertEqual(args.cutoff, "2026-11-25")

    def test_named_ingest_keeps_batch_ids_and_does_not_overwrite(self):
        name = "万华化学集团股份有限公司-20261130-1710"
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"MCA_RUNS_DIR": tmp}):
            root = Path(tmp)
            first_snapshot = root / name / "config_snapshot" / "_snapshot.json"
            for seq, folder in enumerate((name, f"{name}-2"), start=1):
                run_id = f"R-CLI-NAME-{seq}"
                with redirect_stdout(StringIO()) as output, \
                     patch.object(app, "_now", return_value=f"2026-11-30T09:10:0{seq}Z"):
                    code = main(["ingest", "--input", str(ROOT / "fixtures" / "demo_industry.csv"),
                                 "--track", "industry", "--run-id", run_id, "--run-name", name])
                payload = json.loads(output.getvalue())
                self.assertEqual(code, 0)
                self.assertEqual(payload["run_id"], run_id)
                self.assertEqual(Path(payload["run_dir"]), root / folder)
                self.assertTrue((root / folder / "ledger.sqlite").is_file())
            self.assertEqual(json.loads(first_snapshot.read_text(encoding="utf-8"))["frozen_at"],
                             "2026-11-30T09:10:01Z")

    def test_doctor_command_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = app.runs_root
            try:
                app.runs_root = lambda: Path(tmp)  # type: ignore[assignment]
                code = main(["doctor"])
            finally:
                app.runs_root = old  # type: ignore[assignment]
        self.assertEqual(code, 0)

    def test_run_returns_nonzero_when_automatic_report_fails(self):
        cases = (
            ({"side_effect": ContractError("测试报告校验失败")}, "error"),
            ({"side_effect": OSError("报告文件不可写")}, "error"),
            ({"return_value": {"manifest": {"validation": {"ok": False}}}}, "validation"),
        )
        for behavior, field in cases:
            with (self.subTest(behavior=behavior), tempfile.TemporaryDirectory() as run_dir,
                  redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as progress,
                  patch.object(app, "run_batch", return_value={"run_id": "R-TEST", "status": "frozen"}),
                  patch.object(app, "generate_reports", **behavior)):
                (Path(run_dir) / "ledger.sqlite").touch()
                code = main(["run", "--run-dir", run_dir, "--progress"])
                payload = json.loads(output.getvalue())
                self.assertEqual(code, 1)
                self.assertEqual(payload["exit_code"], code)
                self.assertEqual(payload["run_id"], "R-TEST")
                self.assertIn(field, payload["auto_report"])
                self.assertIn("报告失败", progress.getvalue())
                self.assertNotIn("报告已发布", progress.getvalue())
                self.assertIn("退出码 1", progress.getvalue())

    def test_run_failure_still_returns_one_json_object(self):
        with (tempfile.TemporaryDirectory() as run_dir,
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as progress,
              patch.object(app, "run_batch", side_effect=ContractError("批次规则失效")),
              patch.object(app, "generate_reports") as report):
            (Path(run_dir) / "ledger.sqlite").touch()
            code = main(["run", "--run-dir", run_dir, "--progress"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "E_CONTRACT")
        self.assertIn("运行失败 · 批次规则失效", progress.getvalue())
        report.assert_not_called()

    def test_cancelled_run_does_not_attempt_auto_report(self):
        def cancel_batch(_run_dir, *, cancel_token, **_kwargs):
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
            self.assertTrue(cancel_token.cancelled)
            return {"status": "partial", "cancelled": True}

        with (tempfile.TemporaryDirectory() as run_dir,
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as progress,
              patch.object(app, "run_batch", side_effect=cancel_batch),
              patch.object(app, "generate_reports") as report):
            (Path(run_dir) / "ledger.sqlite").touch()
            code = main(["run", "--run-dir", run_dir, "--progress"])
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 130)
        self.assertEqual(payload["exit_code"], code)
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(payload["cancel_reason"], "SIGINT")
        self.assertNotIn("auto_report", payload)
        text = progress.getvalue()
        self.assertEqual(text.count("正在停止"), 1)
        self.assertLess(text.index("正在停止"), text.index("已取消"))
        report.assert_not_called()

    def test_unread_progress_pipe_cannot_block_reports_or_process_exit(self):
        child = """
import sys
from pathlib import Path

from mca_harness import app
from mca_harness.cli import main
from mca_harness.events import Event, EventType

def run_batch(_, *, event_bus, **kwargs):
    summary = {"decision_summary": "公开研究依据 " * 4096}
    for number in range(64):
        event_bus.publish(Event(str(number), "R-PIPE", "planning", EventType.PLAN_PROPOSED, summary))
    return {"status": "frozen"}

def generate_reports(directory, *, cancel_token):
    Path(directory, "published").touch()
    return {"manifest": {"validation": {"ok": True}}}

app.run_batch = run_batch
app.generate_reports = generate_reports
sys.exit(main(["run", "--run-dir", sys.argv[1], "--progress"]))
"""
        env = {**os.environ, "MCA_SKIP_DOTENV": "1", "PYTHONIOENCODING": "utf-8"}
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            (run_dir / "ledger.sqlite").touch()
            with subprocess.Popen([sys.executable, "-B", "-c", child, directory], cwd=ROOT,
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as worker:
                try:
                    # Keep stderr unread until exit. A full pipe must affect only the display.
                    code = worker.wait(timeout=12)
                finally:
                    if worker.poll() is None:
                        worker.kill()
                stdout, stderr = worker.communicate(timeout=5)
            self.assertEqual(code, 0, stderr.decode("utf-8", "replace"))
            self.assertTrue(json.loads(stdout)["auto_report"]["validation"]["ok"])
            self.assertTrue((run_dir / "published").is_file())

    def test_no_progress_no_report_keeps_research_audit(self):
        from mca_harness.store import open_store

        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                                  track="industry", cutoff="2026-11-25",
                                  run_id="R-CLI-QUIET", out_dir=tmp)
            run_dir = Path(info["run_dir"])
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as progress:
                code = main(["run", "--run-dir", str(run_dir), "--no-progress", "--no-report",
                             "--no-react", "--no-mcp", "--no-stream", "--read-ranking", "rules"])
            payload = json.loads(output.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(payload["exit_code"], code)
            self.assertEqual(payload["read_ranking"], "rules")
            self.assertNotIn("auto_report", payload)
            self.assertFalse((run_dir / "reports" / "manifest.json").exists())
            self.assertEqual(progress.getvalue(), "")
            ledger = open_store(run_dir / "ledger.sqlite")
            try:
                self.assertIn("batch_end", {row["event_type"] for row in ledger.list_events(info["run_id"])})
            finally:
                ledger.close()
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as progress:
                code = main(["run", "--run-dir", str(run_dir), "--progress", "--no-report",
                             "--resume", "--no-react", "--no-mcp", "--no-stream"])
            self.assertEqual(code, 0)
            resumed = json.loads(output.getvalue())
            self.assertNotIn("auto_report", resumed)
            self.assertEqual(resumed["read_ranking"], "rules")
            self.assertIn("已跳过（--no-report）", progress.getvalue())


@unittest.skipUnless(
    find_spec("langgraph") and find_spec("langgraph.checkpoint.sqlite"),
    "LangGraph pilot dependencies are not installed",
)
class PlannerResumeTests(unittest.TestCase):
    def _new_batch(self, out_dir: str) -> Path:
        info = app.create_run(
            inputs=[ROOT / "fixtures" / "demo_academic.csv"],
            track="academic", cutoff="2026-11-25", out_dir=out_dir,
        )
        return Path(info["run_dir"])

    def _run(self, run_dir: Path, *flags: str) -> tuple[int, dict]:
        with redirect_stdout(StringIO()) as output:
            code = main([
                "run", "--run-dir", str(run_dir), "--no-report", "--no-progress", "--no-mcp",
                *flags,
            ])
        return code, json.loads(output.getvalue())

    def test_bare_resume_keeps_heuristic_planner_and_rejects_an_explicit_switch(self) -> None:
        from mca_harness.runtime.planner import LlmConfig

        with tempfile.TemporaryDirectory() as directory:
            run_dir = self._new_batch(directory)
            code, first = self._run(
                run_dir, "--academic-engine", "langgraph", "--no-react", "--max-opportunities", "1",
            )
            self.assertEqual(code, 0)
            self.assertEqual(first["model_runtime"]["planner"], "heuristic")
            self.assertTrue(first["pending_opportunities"])

            with patch.object(LlmConfig, "from_env") as configured_model:
                code, resumed = self._run(run_dir, "--resume", "--max-opportunities", "2")
                self.assertEqual(code, 0)
                self.assertEqual(resumed["model_runtime"]["planner"], "heuristic")
                self.assertEqual(resumed["model_runtime"]["calls"]["http_calls"], 0)
                self.assertLess(
                    len(resumed["pending_opportunities"]), len(first["pending_opportunities"]),
                )
                code, mismatch = self._run(run_dir, "--resume", "--react")
                self.assertEqual(code, 1)
                self.assertIn("heuristic", mismatch["error"]["message"])
                configured_model.assert_not_called()

    def test_model_planner_cannot_silently_downgrade_when_resumed_without_credentials(self) -> None:
        from mca_harness.runtime.planner import LlmConfig
        from mca_harness.store import open_store
        from mca_harness.tools.async_http import AsyncHttpClient, AsyncHttpResponse

        async def mock_reply(
            _url: str, _payload: dict, **_options: object,
        ) -> AsyncHttpResponse:
            content = json.dumps({"actions": [{"action": "finish"}]})
            body = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
            return AsyncHttpResponse(200, {}, body)

        with tempfile.TemporaryDirectory() as directory:
            run_dir = self._new_batch(directory)
            llm = LlmConfig(base_url="http://localhost", api_key="", model="fixture")
            with (patch.dict(os.environ, {"MCA_REACT_PLANNING_OUTPUT": "json"}),
                  patch.object(LlmConfig, "from_env", return_value=llm),
                  patch.object(AsyncHttpClient, "post_json", side_effect=mock_reply)):
                code, first = self._run(
                    run_dir, "--academic-engine", "langgraph", "--react",
                    "--max-opportunities", "1",
                )
            self.assertEqual(code, 0)
            self.assertEqual(first["model_runtime"]["planner"], "react")
            self.assertTrue(first["pending_opportunities"])
            run_id = first["run_id"]
            with open_store(run_dir / "ledger.sqlite") as ledger:
                before = ledger.get_run(run_id).to_dict(), ledger.list_events(run_id)
            with patch.object(LlmConfig, "from_env", return_value=None):
                code, failure = self._run(run_dir, "--resume")
            self.assertEqual(code, 1)
            self.assertIn("MCA_LLM_BASE_URL", failure["error"]["message"])
            with open_store(run_dir / "ledger.sqlite") as ledger:
                after = ledger.get_run(run_id).to_dict(), ledger.list_events(run_id)
                self.assertEqual(after, before)


class RunLockTests(unittest.TestCase):
    _offline_flags = ["--no-react", "--no-mcp", "--no-stream"]
    _pause_at_drain_and_report = """
import sys
from pathlib import Path
from mca_harness import app
from mca_harness.cli import main
from mca_harness.printer import StdoutPrinter

detach = StdoutPrinter.detach
render = app._render_report_files

def pause(name):
    Path(sys.argv[2], name).touch()
    if sys.stdin.readline() != 'continue\\n':
        raise RuntimeError('parent did not release the test barrier')

def detach_and_pause(printer):
    if printer.bus.handler_count:
        pause('draining')
    detach(printer)

def render_and_pause(*args, **kwargs):
    manifest = render(*args, **kwargs)
    pause('staged')
    return manifest

StdoutPrinter.detach = detach_and_pause
app._render_report_files = render_and_pause
from tests.report_stub import offline_report_writer
with offline_report_writer():
    sys.exit(main(sys.argv[3:]))
"""

    def _wait_for_marker(self, worker, marker, worker_stderr):
        deadline = time.monotonic() + 30
        while not marker.exists():
            if worker.poll() is not None:
                stdout, _ = worker.communicate()
                worker_stderr.seek(0)
                stderr = worker_stderr.read().decode("utf-8")
                self.fail(f"批次在 {marker.name} 前退出：{stdout}\n{stderr}")
            if time.monotonic() >= deadline:
                self.fail(f"等待批次到达 {marker.name} 超时")
            time.sleep(0.02)

    def test_two_cli_processes_exclude_each_other_until_after_report(self):
        env = {**os.environ, "MCA_SKIP_DOTENV": "1", "PYTHONIOENCODING": "utf-8"}
        options = {"env": env, "encoding": "utf-8"}
        for kill in (False, True):
            with self.subTest(kill=kill), tempfile.TemporaryDirectory() as tmp:
                info = app.create_run(inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                                      track="industry", out_dir=tmp, run_id="R-CLI-LOCK",
                                      run_name="中文 批次")
                run_dir = Path(info["run_dir"])
                alias = Path(run_dir.name) / ".." / run_dir.name
                run_args = ["run", "--run-dir", str(run_dir), "--progress", *self._offline_flags]
                contend_run = ["run", "--run-dir", str(alias), "--no-progress", *self._offline_flags]
                contend_report = ["report", "--run-dir", str(alias)]
                manifest = run_dir / "reports" / "manifest.json"

                def invoke(args):
                    offline_entry = ("import sys; from mca_harness.cli import main; "
                                     "from tests.report_stub import offline_report_writer; "
                                     "with_fixture = offline_report_writer(); with_fixture.start(); sys.exit(main())")
                    return subprocess.run([sys.executable, "-c", offline_entry, *args],
                                          cwd=tmp, capture_output=True, timeout=30,
                                          env={**env, "PYTHONPATH": str(ROOT)}, encoding="utf-8")

                def assert_busy(args):
                    contender = invoke(args)
                    self.assertEqual(contender.returncode, 1, contender.stderr)
                    payload = json.loads(contender.stdout)
                    self.assertEqual(payload["exit_code"], contender.returncode)
                    self.assertEqual(payload["error"]["code"], "E_RUN_BUSY")
                    self.assertIn("批次正在运行", contender.stderr)
                    self.assertFalse(manifest.exists())

                with (tempfile.TemporaryFile() as worker_stderr,
                      subprocess.Popen([sys.executable, "-c", self._pause_at_drain_and_report,
                                        "barriers", tmp, *run_args], cwd=ROOT, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=worker_stderr, **options) as worker):
                    try:
                        self._wait_for_marker(worker, Path(tmp) / "draining", worker_stderr)
                        assert_busy(contend_run)
                        worker.stdin.write("continue\n")
                        worker.stdin.flush()
                        self._wait_for_marker(worker, Path(tmp) / "staged", worker_stderr)
                        assert_busy(contend_run)
                        assert_busy(contend_report)
                        if kill:
                            worker.kill()
                            worker.communicate(timeout=30)
                            self.assertNotEqual(worker.returncode, 0)
                            self.assertFalse(manifest.exists())
                        else:
                            stdout, _ = worker.communicate("continue\n", timeout=30)
                            worker_stderr.seek(0)
                            stderr = worker_stderr.read().decode("utf-8")
                            self.assertEqual(worker.returncode, 0, stderr)
                            self.assertTrue(json.loads(stdout)["auto_report"]["validation"]["ok"])
                            self.assertIn("报告已发布", stderr)
                            self.assertTrue(manifest.is_file())
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                            worker.communicate(timeout=30)

                self.assertTrue((run_dir / ".mca-run.lock").is_file())
                published = invoke(contend_report)
                self.assertEqual(published.returncode, 0, published.stderr)
                self.assertTrue(json.loads(published.stdout)["manifest"]["validation"]["ok"])

    def test_invalid_directory_does_not_create_batch_or_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
                code = main(["run", "--run-dir", str(missing), *self._offline_flags])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["error"]["code"], "E_INPUT")
            self.assertFalse(missing.exists())
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = main(["report", "--run-dir", tmp])
            self.assertEqual(code, 2)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_lock_file_open_failure_is_not_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ledger.sqlite").touch()
            (Path(tmp) / ".mca-run.lock").mkdir()
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as stderr:
                code = main(["run", "--run-dir", tmp, "--progress", *self._offline_flags])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(output.getvalue())["error"]["code"], "E_UNEXPECTED")
            self.assertNotIn("批次正在运行", stderr.getvalue())


class AppServiceTests(unittest.TestCase):
    def test_failed_batch_closes_owned_mcp_worker_and_keeps_injected_worker(self) -> None:
        from mca_harness.runtime.runner import ResearchRunner
        from mca_harness.tools.mcp_client import McpStdioClient

        for injected in (False, True):
            with self.subTest(injected=injected), tempfile.TemporaryDirectory() as directory:
                info = app.create_run(
                    inputs=[ROOT / "fixtures" / "demo_live_academic.csv"], track="academic",
                    cutoff="2026-11-25", out_dir=directory,
                )
                child = McpStdioClient([sys.executable, "-c", "import sys; sys.stdin.read()"])
                self.addCleanup(child.close)

                def fail_after_launch(
                    runner: ResearchRunner, *_args: object, **_options: object,
                ) -> None:
                    connector = runner.registry.connectors["paper_mcp"]
                    if injected:
                        self.assertIs(connector._client, child)
                    else:
                        connector._client = child
                    child.start()
                    self.assertTrue(child.is_running)
                    raise RuntimeError("synthetic worker failure")

                with (patch.object(ResearchRunner, "run_batch", fail_after_launch),
                      self.assertRaisesRegex(RuntimeError, "synthetic worker failure")):
                    app.run_batch(
                        info["run_dir"], offline=not injected, use_react=False,
                        mcp_client=child if injected else None,
                    )
                self.assertEqual(child.is_running, injected)
                child.close()

    def setUp(self):
        writer = offline_report_writer()
        writer.start()
        self.addCleanup(writer.stop)

    def test_doctor_reports_config_and_fixtures(self):
        report = app.doctor()
        self.assertTrue(report["config"]["ok"])
        self.assertEqual(report["config"]["cards"], 30)
        self.assertEqual(report["config"]["sources"], 36)
        self.assertGreaterEqual(report["fixtures"]["count"], 7)
        self.assertEqual(report["ledger"]["quick_check"], "ok")

    def test_fixture_list_includes_public_records(self):
        events = {f["event_id"] for f in app.list_fixtures()}
        for required in ("PE-BTBU-2025-02-06", "PE-CCGP-2026-06-24",
                         "PE-NATURE-2024-11-06", "PE-CNINFO-2026-04-21-WANHUA"):
            self.assertIn(required, events)
        with_claims = [f for f in app.list_fixtures() if f["claims"] > 0]
        self.assertGreaterEqual(len(with_claims), 6)

    def test_report_without_frozen_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            info = app.create_run(
                inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                track="industry", cutoff="2026-11-25",
                run_id="R-CLI-NOSNAP", out_dir=runs)
            with self.assertRaises(Exception) as ctx:
                app.generate_reports(info["run_dir"])
            self.assertIn("冻结", str(ctx.exception))

    def test_config_snapshot_is_frozen_with_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            info = app.create_run(
                inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                track="industry", cutoff="2026-11-25",
                run_id="R-CLI-SNAP", out_dir=runs)
            snapshot = Path(info["run_dir"]) / "config_snapshot"
            self.assertTrue((snapshot / "manifest.json").exists())
            self.assertTrue((snapshot / "rubric.v1.json").exists())
            meta = json.loads((snapshot / "_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["config_digest"], info["config_digest"])

    def test_report_checks_already_cancelled_token_before_opening_ledger(self):
        from mca_harness.runtime.async_runtime import CancellationToken, RunCancelled

        token = CancellationToken()
        token.cancel("test before open")
        with patch.object(app, "_open_run") as open_run:
            with self.assertRaisesRegex(RunCancelled, "test before open"):
                app.generate_reports("unused", cancel_token=token)
        open_run.assert_not_called()

    def test_auto_report_sigint_before_and_during_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                                  track="industry", run_id="R-CLI-REPORT-SIGINT", out_dir=tmp)
            run_dir = Path(info["run_dir"])
            args = ["run", "--run-dir", str(run_dir), "--progress",
                    "--no-react", "--no-mcp", "--no-stream"]
            app.run_batch(run_dir, offline=True, use_react=False, use_mcp=False, stream_model=False)
            reports = app.generate_reports(run_dir)
            previous = {Path(name): Path(name).read_bytes() for name in reports["files"].values()}
            manifest_path = Path(reports["files"]["manifest"])
            render = app._render_report_files
            replace = Path.replace

            def send_sigint():
                signal.raise_signal(signal.SIGINT)

            def render_then_cancel(*args, **kwargs):
                manifest = render(*args, **kwargs)
                self.assertTrue(manifest["validation"]["ok"])
                send_sigint()
                return manifest

            for stage in ("rendered", "backed_up", "replaced"):
                with self.subTest(stage=stage):
                    def copy_then_cancel(*args, **kwargs):
                        result = copy(*args, **kwargs)
                        send_sigint()
                        return result

                    def replace_then_cancel(source, target):
                        result = replace(source, target)
                        if target.parent == manifest_path.parent:
                            send_sigint()
                        return result

                    copy = app.shutil.copy2
                    if stage == "rendered":
                        hook = patch.object(app, "_render_report_files", render_then_cancel)
                    elif stage == "backed_up":
                        hook = patch.object(app.shutil, "copy2", copy_then_cancel)
                    else:
                        hook = patch.object(Path, "replace", replace_then_cancel)
                    with (hook, patch.object(app, "_now", return_value="2026-11-30T10:20:30Z"),
                          redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as stderr):
                        code = main([*args, "--resume"])
                    payload = json.loads(output.getvalue())
                    self.assertEqual(payload["exit_code"], code)
                    if stage != "replaced":
                        self.assertEqual(code, 130)
                        self.assertEqual(payload["status"], "cancelled")
                        self.assertEqual(payload["cancel_reason"], "SIGINT")
                        self.assertNotIn("auto_report", payload)
                        self.assertIn("本次未自动发布报告", stderr.getvalue())
                        self.assertEqual({path: path.read_bytes() for path in previous}, previous)
                    else:
                        self.assertEqual(code, 0, stderr.getvalue())
                        self.assertTrue(payload["auto_report"]["validation"]["ok"])
                        self.assertIn("报告已发布", stderr.getvalue())
                        self.assertEqual(json.loads(manifest_path.read_bytes())["generated_at"],
                                         "2026-11-30T10:20:30Z")
                    self.assertFalse(list(run_dir.glob(".mca-reports-*")))

    def test_report_failures_preserve_previous_deliverables(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(
                inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                track="industry", cutoff="2026-11-25", run_id="R-CLI-PUBLISH", out_dir=tmp)
            run_dir = Path(info["run_dir"])
            app.run_batch(run_dir, offline=True, use_react=False)
            result = app.generate_reports(run_dir)
            reports = run_dir / "reports"
            previous = {name: (reports / name).read_bytes()
                        for name in ("analysis.json", "report.md", "manifest.json")}
            self.assertTrue(result["manifest"]["validation"]["comprehensive"]["ok"])
            legacy = reports / "analysis.md"
            legacy.write_text("上一版评估", encoding="utf-8")
            from mca_harness.reporting.reader import render_reader_report

            def missing_comprehensive(**kwargs):
                if not kwargs.get("track") and kwargs.get("kind", "report") == "report":
                    return ""
                return render_reader_report(**kwargs)

            with patch("mca_harness.reporting.reader.render_reader_report", side_effect=missing_comprehensive):
                with self.assertRaisesRegex(ContractError, "综合报告缺少章节"):
                    app.generate_reports(run_dir)
            self.assertEqual({name: (reports / name).read_bytes() for name in previous}, previous)
            self.assertTrue(legacy.is_file())

            replace = Path.replace

            def locked_workbook(source, destination):
                if destination.name == "candidates.xlsx":
                    raise PermissionError("workbook is open")
                return replace(source, destination)

            with patch.object(app, "_now", return_value="2026-11-20T00:00:00Z"), \
                 patch.object(Path, "replace", locked_workbook):
                with self.assertRaisesRegex(PermissionError, "workbook is open"):
                    app.generate_reports(run_dir)
            self.assertEqual({name: (reports / name).read_bytes() for name in previous}, previous)
            self.assertFalse(list(run_dir.glob(".mca-reports-*")))

            def locked_manifest(source, destination):
                if destination == reports / "manifest.json":
                    raise PermissionError("manifest is open")
                return replace(source, destination)

            with patch.object(Path, "replace", locked_manifest):
                with self.assertRaisesRegex(PermissionError, "manifest is open"):
                    app.generate_reports(run_dir)
            self.assertEqual({name: (reports / name).read_bytes() for name in previous}, previous)
            self.assertEqual(legacy.read_text(encoding="utf-8"), "上一版评估")

            notes = reports / "notes.md"
            notes.write_text("人工备注", encoding="utf-8")
            app.generate_reports(run_dir)
            self.assertFalse(legacy.exists())
            archived = list((run_dir / ".mca-report-history").rglob("analysis.md"))
            self.assertEqual([item.read_text(encoding="utf-8") for item in archived], ["上一版评估"])
            self.assertEqual(notes.read_text(encoding="utf-8"), "人工备注")

    def test_published_claims_require_original_body_and_fingerprint(self):
        from mca_harness.store import open_store

        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                                  track="industry", cutoff="2026-11-25",
                                  run_id="R-CLI-PROOF", out_dir=tmp)
            run_dir = Path(info["run_dir"])
            app.run_batch(run_dir, offline=True, use_react=False)
            result = app.generate_reports(run_dir)
            manifest_path = Path(result["files"]["manifest"])
            previous = manifest_path.read_bytes()
            ledger = open_store(run_dir / "ledger.sqlite")
            try:
                claim = next(claim for claim in ledger.list_claims_by_run("R-CLI-PROOF")
                             if claim.status.value == "accepted")
            finally:
                ledger.close()
            body_path = run_dir / "documents" / f"{claim.document_id}.txt"
            original = body_path.read_bytes()
            body_path.unlink()
            with self.assertRaisesRegex(ContractError, "批次内正文"):
                app.generate_reports(run_dir)
            body_path.write_bytes(original + b"changed but the cited excerpt is still present")
            with self.assertRaisesRegex(ContractError, "冻结指纹"):
                app.generate_reports(run_dir)
            with self.assertRaisesRegex(ContractError, "冻结指纹"):
                app.export_workbook(run_dir, Path(tmp) / "candidate.xlsx")
            self.assertEqual(manifest_path.read_bytes(), previous)

    def test_publication_rejects_post_freeze_business_row_changes(self):
        from mca_harness.store import open_store

        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                                  track="industry", cutoff="2026-11-25",
                                  run_id="R-CLI-FROZEN", out_dir=tmp)
            run_dir = Path(info["run_dir"])
            app.run_batch(run_dir, offline=True, use_react=False)
            result = app.generate_reports(run_dir)
            self.assertIn("view_digest_v2", result["manifest"])
            ledger = open_store(run_dir / "ledger.sqlite")
            try:
                score = ledger.list_scores("R-CLI-FROZEN")[0]
                rank = score.rank
                score.rank = 999
                ledger.save_score(score)
                with self.assertRaisesRegex(ContractError, "评分在冻结后发生变化"):
                    app.generate_reports(run_dir)
                score.rank = rank
                ledger.save_score(score)
                prior = ledger.evidence_digest("R-CLI-FROZEN")
                ledger.conn.execute("UPDATE claims SET payload=json_set(payload,'$.fact',?)",
                                    ("此处修改不会改变以前的证据摘要",))
                ledger.conn.commit()
                self.assertEqual(ledger.evidence_digest("R-CLI-FROZEN"), prior)
                with self.assertRaisesRegex(ContractError, "业务记录在冻结后发生变化"):
                    app.generate_reports(run_dir)
            finally:
                ledger.close()

    def test_snapshot_identifies_the_frozen_business_view(self):
        from mca_harness.store import open_store

        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(inputs=[ROOT / "fixtures" / "demo_industry.csv"],
                                  track="industry", cutoff="2026-11-25",
                                  run_id="R-CLI-SNAPSHOT", out_dir=tmp)
            run_dir = Path(info["run_dir"])
            with patch("mca_harness.util.utc_now_iso", return_value="2026-11-29T10:00:01Z"):
                first = app.run_batch(run_dir, offline=True, use_react=False)
                app.generate_reports(run_dir)
            with patch("mca_harness.util.utc_now_iso", return_value="2026-11-29T10:00:11Z"):
                replay = app.run_batch(run_dir, offline=True, use_react=False, resume=True)
            self.assertEqual(replay["snapshot_id"], first["snapshot_id"])

            ledger = open_store(run_dir / "ledger.sqlite")
            try:
                original = ledger.get_snapshot(first["snapshot_id"], "R-CLI-SNAPSHOT")
                opportunity = ledger.list_opportunities("R-CLI-SNAPSHOT")[0]
                opportunity.notes = "补录执行单元复核说明"
                ledger.update_opportunity(opportunity)
            finally:
                ledger.close()
            with patch("mca_harness.util.utc_now_iso", return_value="2026-11-29T10:00:21Z"):
                refreshed = app.run_batch(run_dir, offline=True, use_react=False, resume=True)
            self.assertNotEqual(refreshed["snapshot_id"], first["snapshot_id"])
            ledger = open_store(run_dir / "ledger.sqlite")
            try:
                self.assertEqual(ledger.get_snapshot(first["snapshot_id"], "R-CLI-SNAPSHOT").payload,
                                 original.payload)
            finally:
                ledger.close()


if __name__ == "__main__":
    unittest.main()
