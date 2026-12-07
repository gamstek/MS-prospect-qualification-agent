"""Offline fixtures for publication and retention tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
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


@contextmanager
def offline_demo_run() -> Iterator[Path]:
    """Build a frozen demo ledger from the repository's public fixtures."""
    from mca_harness import app, util

    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    with TemporaryDirectory() as directory:
        with patch.object(util, "utc_now_iso", return_value="2026-11-25T00:00:00Z"):
            info = app.create_run(
                inputs=[fixtures / "demo_academic.csv", fixtures / "demo_industry.csv"],
                track="auto",
                cutoff="2026-11-25",
                run_id="R-DEMO-FIX",
                out_dir=directory,
            )
            path = Path(info["run_dir"])
            app.run_batch(
                path, offline=True, use_react=False, use_mcp=False, read_ranking="baseline"
            )
        yield path
