"""工具层连接器集合。

按 ``docs/CONTRACTS.md`` §4.2 提供：``offline``、``openalex``、``crossref``、
``paper_mcp``、``http_html``、``manual`` 六个来源适配器，以及 ``read_document``
包装（``http_html.HttpHtmlConnector``）与 ``reader.DocumentReaderConnector``。
"""

from __future__ import annotations

from ..reader import DocumentReader, DocumentReaderConnector
from .bocha import BochaSearchConnector
from .base import BaseConnector, Connector, ConnectorContext, ReadRequest, SearchRequest, SourceStatus, ToolResult
from .crossref import CrossrefConnector
from .http_html import HttpHtmlConnector
from .manual import ManualConnector
from .offline import OfflineConnector
from .openalex import OpenAlexConnector
from .paper_mcp import PaperMcpConnector, parse_mcp_command

__all__ = [
    "BaseConnector",
    "BochaSearchConnector",
    "Connector",
    "ConnectorContext",
    "CrossrefConnector",
    "DocumentReader",
    "DocumentReaderConnector",
    "HttpHtmlConnector",
    "ManualConnector",
    "OfflineConnector",
    "OpenAlexConnector",
    "PaperMcpConnector",
    "ReadRequest",
    "SearchRequest",
    "SourceStatus",
    "ToolResult",
    "parse_mcp_command",
]
