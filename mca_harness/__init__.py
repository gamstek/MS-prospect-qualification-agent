"""Material-domain customer discovery harness (MCA).

A single-process research harness with a persistent SQLite evidence ledger.
The package is deliberately dependency-light: the Python standard library is
enough to run a batch, while optional third-party packages (openpyxl, pypdf)
unlock workbook import/export and PDF text extraction.

Design documents (repository root):

* ``材料领域潜在商业客户发掘 Agent 设计方案 V2.md``  -- business contract
* ``材料客户发掘 Agent 与 Harness 技术设计.md``      -- runtime contract
* ``Paper_Search_MCP_ARS_Architecture_Review.md``   -- reference architecture
"""

__all__ = ["__version__", "SCHEMA_VERSION"]

__version__ = "1.0.0"
SCHEMA_VERSION = "1"
