"""Public attachments explicitly listed by supported procurement publishers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

from .. import util


GD_ATTACHMENT_HOST = "ygp.gdzwfw.gov.cn"
GD_DOWNLOAD = f"https://{GD_ATTACHMENT_HOST}/ggzy-portal/base/sys-file/download"
PUBLISHER_HOSTS = {
    "gdzbcg.com.cn": {"gdzbcg.com.cn", "www.gdzbcg.com.cn"},
    "chengezhao.com": {"chengezhao.com", "www.chengezhao.com"},
    "c.cnbm.com.cn": {"c.cnbm.com.cn"},
    GD_ATTACHMENT_HOST: {GD_ATTACHMENT_HOST},
}
_FILE_SUFFIX = re.compile(r"\.(pdf|docx|doc)$", re.I)
_FILE_ID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
_GD_PATH = re.compile(r"/ggzy-portal/base/sys-file/download/v3/(" + _FILE_ID + r")$", re.I)
_FLOW_ID = re.compile(r"[0-9]{1,24}")
_FILE_ROLES = (
    ("delivery_acceptance", re.compile(r"(?:交付|到货|履约|设备|安装)验收(?:报告|记录|纪要|结论|单|结果|证书)")),
    ("calibration", re.compile(r"(?:校准|检定|检校)(?:证书|报告|记录|结果)")),
    ("operating_log", re.compile(r"(?:试运行|试生产|联动调试|设备运行|运行)(?:记录|报告|台账|日志)")),
    ("tender_specification", re.compile(r"招标文件|采购文件|技术规格|技术参数|设备清单|需求书|采购需求|技术要求|货物清单|技术规范")),
    ("evaluation", re.compile(r"评标报告|评审报告")),
    ("contract", re.compile(r"合同|履约")),
    ("publication", re.compile(r"公告|公示|澄清|补遗")),
)
_EXCLUDE_LABEL = re.compile(r"授权代表|身份[证證]|联系方式|营业执照|报名申请|企业资质|个人信息")
MAX_PUBLIC_ATTACHMENTS = 8
MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024


def attachment_role(name: str) -> str:
    return next((role for role, pattern in _FILE_ROLES if pattern.search(name)), "other")


def attachment_host_allowed(parent_url: str, url: str) -> bool:
    allowed = PUBLISHER_HOSTS.get(util.domain_of(parent_url), set())
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc in allowed and not parts.fragment
            and not re.search(r"[\x00-\x20\\]", url))


def gd_precheck_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    path = _GD_PATH.fullmatch(parts.path)
    if (path and parts.scheme == "https" and parts.netloc == GD_ATTACHMENT_HOST and not parts.fragment
            and _FLOW_ID.fullmatch(parts.query)):
        return f"{GD_DOWNLOAD}/precheck/{path[1]}"
    return ""


def _file_entry(parent: str, url: str, title: str) -> dict[str, str] | None:
    name = util.clip(util.norm_text(title), 180)
    if not attachment_host_allowed(parent, url) or not name or _EXCLUDE_LABEL.search(name):
        return None
    filename = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    path_suffix = _FILE_SUFFIX.search(filename)
    label_suffix = _FILE_SUFFIX.search(name)
    if re.search(r"\.[a-z0-9]{1,6}$", filename, re.I) and not path_suffix:
        return None
    suffix = label_suffix or path_suffix
    if not suffix:
        return None
    expected_type = suffix[1].lower()
    if path_suffix and path_suffix[1].lower() != expected_type:
        return None
    return {"url": url, "title": name, "expected_type": expected_type,
            "attachment_role": attachment_role(f"{name} {filename}")}


def _ordered(entries: list[dict[str, str]]) -> list[dict[str, str]]:
    priority = {"delivery_acceptance": -3, "calibration": -2, "operating_log": -1,
                "tender_specification": 0, "evaluation": 1, "contract": 2,
                "publication": 3, "other": 4}
    unique = {}
    for entry in sorted(entries, key=lambda entry: priority[entry["attachment_role"]]):
        unique.setdefault(entry["url"], entry)
    return list(unique.values())[:MAX_PUBLIC_ATTACHMENTS]


class _LinkedFiles(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.files: list[dict[str, str]] = []
        self.link: dict[str, str] = {}
        self.label: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "a":
            self.link = dict(attrs)
            self.label = []

    def handle_data(self, data: str) -> None:
        if self.link:
            self.label.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self.link:
            return
        link, self.link = self.link, {}
        href = link.get("href")
        if not href or href.startswith(("#", "javascript:")):
            return
        url = urljoin(self.page_url, href)
        name = link.get("title") or "".join(self.label).strip() or link.get("download")
        if name and (entry := _file_entry(self.page_url, url, name)):
            self.files.append(entry)


def html_procurement_attachments(page_url: str, html: str) -> list[dict[str, str]]:
    if util.domain_of(page_url) not in PUBLISHER_HOSTS:
        return []
    parser = _LinkedFiles(page_url)
    parser.feed(html)
    parser.close()
    return _ordered(parser.files)


def guangdong_procurement_attachments(page_url: str, columns: list[Any]) -> list[dict[str, str]]:
    """Shape used by the V3 portal's published attachment list."""
    if not util.guangdong_trade_notice_url(page_url):
        return []
    entries: list[dict[str, str]] = []
    for column in columns:
        if not isinstance(column, Mapping) or not isinstance(column.get("noticeFileBOList"), list):
            continue
        for row in column["noticeFileBOList"]:
            if not isinstance(row, Mapping):
                continue
            name = str(row.get("fileName") or "")
            raw_url = str(row.get("url") or "").strip()
            guid = str(row.get("rowGuid") or "")
            flow = str(row.get("flowId") or "")
            if re.fullmatch(_FILE_ID, guid, re.I) and _FLOW_ID.fullmatch(flow):
                url = f"{GD_DOWNLOAD}/v3/{quote(guid)}?{flow}"
            elif raw_url:
                url = urljoin(page_url, raw_url)
                if urlsplit(url).path.startswith("/ggzy-portal/base/sys-file/download/") and not gd_precheck_url(url):
                    continue
            else:
                continue
            if entry := _file_entry(page_url, url, name):
                entries.append(entry)
    return _ordered(entries)
