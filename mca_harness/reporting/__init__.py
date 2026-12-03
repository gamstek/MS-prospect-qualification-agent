"""Reporting layer: eight-section Markdown reports and workbook export.

Public API (``docs/CONTRACTS.md`` §6.2 / §6.3):

* :func:`mca_harness.reporting.report.render_track_report`
* :func:`mca_harness.reporting.report.render_summary`
* :func:`mca_harness.reporting.report.traceability_check`
* :func:`mca_harness.reporting.workbook.export_workbook`
* :func:`mca_harness.reporting.workbook.export_csv_dir`
"""

from __future__ import annotations

from .report import render_summary, render_track_report, traceability_check
from .workbook import export_csv_dir, export_workbook

__all__ = [
    "render_track_report",
    "render_summary",
    "traceability_check",
    "export_workbook",
    "export_csv_dir",
]
