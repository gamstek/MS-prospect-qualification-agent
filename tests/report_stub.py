"""Offline stand-in for existing publication tests that exercise artifact contracts."""

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


class FixtureReportWriter:
    model = "offline-fixture"
    calls = 0

    def render(self, run, config, views, *, traceable, read_document):
        from mca_harness.reporting.reader import render_reader_report

        self.calls += 1
        return render_reader_report(run=run, config=config, views=views, traceable=traceable,
                                    read_document=read_document)


@contextmanager
def _fixture_writer(config, cancel_token=None):
    yield FixtureReportWriter()


def offline_report_writer():
    return patch("mca_harness.reporting.narrative.zhipu_report_writer", _fixture_writer)


def freeze_demo_run(out_dir: Path) -> Path:
    """Build a scored demo ledger from versioned fixtures without a report API call."""
    from mca_harness import app

    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    info = app.create_run(
        inputs=[fixtures / "demo_academic.csv", fixtures / "demo_industry.csv"],
        track="auto", cutoff="2026-11-25", run_id="R-DEMO-FIX", out_dir=out_dir,
    )
    target = Path(info["run_dir"])
    app.run_batch(target, offline=True, use_react=False, use_mcp=False, academic_engine="native")
    return target
