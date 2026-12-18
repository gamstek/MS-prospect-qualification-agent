"""Capture public-record fixtures for offline replay.

Run once with network access (2026-11-25 baseline):

    python scripts/capture_public_records.py

The script does **not** fabricate evidence.  For every record it stores:

* ``meta.json``  -- publisher, URL, dates, access level, source family, fetch time,
  HTTP status and the SHA-256 of the raw response;
* ``text.txt``   -- the text actually read (HTML visible text, PDF page excerpt,
  rendered JSON metadata), with page/paragraph markers used as locators;
* ``raw/``       -- the raw response body, kept only when legally reasonable.

The China Government Procurement award page returned HTTP 403 on the capture
date, so that fixture is a *manual transcription* of the facts recorded in the
business design (project number, second tender, amount, award date); it is marked
``manual_transcription`` and subject to the verifier's anchor cap of four.

Claims annotations live in ``claims.json`` files written by
``scripts/annotate_public_records.py`` after a human/agent review of the
captured text; quotes are validated against ``text.txt`` at capture time.
"""

from __future__ import annotations

import hashlib
import html.parser
import json
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "public_events"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class _TextExtractor(html.parser.HTMLParser):
    """Visible-text extractor: one output line per block element."""

    BLOCK = {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "br", "td", "th"}
    SKIP = {"script", "style", "noscript", "svg", "head", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1
            return
        if tag in self.BLOCK and self._skip_depth == 0:
            self._flush()

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag in self.BLOCK and self._skip_depth == 0:
            self._flush()

    def handle_data(self, data):
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self._parts.append(text)

    def _flush(self):
        if self._parts:
            line = " ".join(self._parts)
            line = re.sub(r"\s+", " ", line).strip()
            if line:
                self.blocks.append(line)
            self._parts = []

    def close(self):
        super().close()
        self._flush()


def html_to_blocks(raw: bytes) -> list[str]:
    text = raw.decode("utf-8", errors="replace")
    parser = _TextExtractor()
    parser.feed(text)
    parser.close()
    return parser.blocks


_PHONE = re.compile(r"1[3-9]\d{9}")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact_pii(text: str) -> str:
    """Remove private contact data that must never enter the evidence ledger.

    The capture keeps the *fact* a public notice states but masks personal
    mobile numbers and e-mail addresses (design §7: private phone numbers and
    personal e-mail are not stored).
    """
    text = _PHONE.sub(lambda m: m.group(0)[:3] + "****" + m.group(0)[-4:], text)
    return _EMAIL.sub(lambda m: m.group(0).split("@")[0][:2] + "***@" + m.group(0).split("@")[1], text)


def fetch(url: str, *, timeout: int = 40) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json,application/pdf;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, b"", exc.headers.get("Content-Type", "") if exc.headers else ""
    except (urllib.error.URLError, TimeoutError) as exc:
        return 0, b"", str(exc)


@dataclass
class Event:
    event_id: str
    source_id: str
    url: str
    publisher: str
    title: str
    doc_type: str
    publish_date: str | None
    event_date: str | None
    access_level: str
    source_family: str
    language: str
    keywords: list[str]
    entities: list[dict] = field(default_factory=list)
    related_event_ids: list[str] = field(default_factory=list)
    notes: str = ""
    locator_kind: str = "paragraph"
    http_status: int | None = None
    content_type: str = ""
    fetched_at: str = ""
    raw_sha256: str = ""
    raw_file: str = ""
    text_file: str = "text.txt"
    claims_file: str = "claims.json"
    text_chars: int = 0
    transcription_note: str = ""
    base_revision: str = "2026-11-25"


def _scene_dir(event: Event) -> Path:
    return FIXTURES / event.event_id


def write_event(event: Event, text: str, raw: bytes = b"") -> None:
    text = redact_pii(text)
    directory = _scene_dir(event)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "text.txt").write_text(text, encoding="utf-8", newline="\n")
    event.text_chars = len(text)
    if raw:
        raw_dir = directory / "raw"
        raw_dir.mkdir(exist_ok=True)
        suffix = ".json" if event.content_type.startswith("application/json") else ".bin"
        raw_path = raw_dir / f"response{suffix}"
        raw_path.write_bytes(raw)
        event.raw_file = str(raw_path.relative_to(directory)).replace("\\", "/")
        event.raw_sha256 = hashlib.sha256(raw).hexdigest()
    meta = {
        "event_id": event.event_id,
        "source_id": event.source_id,
        "url": event.url,
        "publisher": event.publisher,
        "title": event.title,
        "doc_type": event.doc_type,
        "publish_date": event.publish_date,
        "event_date": event.event_date,
        "access_level": event.access_level,
        "source_family": event.source_family,
        "language": event.language,
        "locator_kind": event.locator_kind,
        "fetched_at": event.fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "http_status": event.http_status,
        "content_type": event.content_type,
        "raw_sha256": event.raw_sha256,
        "raw_file": event.raw_file,
        "keywords": event.keywords,
        "entities": event.entities,
        "related_event_ids": event.related_event_ids,
        "notes": event.notes,
        "transcription_note": event.transcription_note,
        "base_revision": event.base_revision,
        "text_file": event.text_file,
        "claims_file": event.claims_file,
        "text_chars": event.text_chars,
    }
    (directory / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"[fixture] {event.event_id}: {event.text_chars} chars, status={event.http_status}")


# --------------------------------------------------------------------------- #
# 1. China Government Procurement award notice (blocked -> manual transcription)
# --------------------------------------------------------------------------- #
def capture_ccgp_award() -> None:
    event = Event(
        event_id="PE-CCGP-2026-06-24",
        source_id="S10",
        url="https://www.ccgp.gov.cn/cggg/zygg/zbgg/202606/t20260624_26801542.htm",
        publisher="中国政府采购网",
        title="中国科学院物理研究所高通量自动化X射线衍射仪采购项目中标公告",
        doc_type="procurement_notice",
        publish_date="2026-06-24",
        event_date="2026-06-24",
        access_level="manual_transcription",
        source_family="procurement:OITC-G260571611",
        language="zh",
        keywords=["中国科学院物理研究所", "高通量", "自动化", "X射线衍射仪", "XRD",
                  "OITC-G260571611", "中标", "采购", "120万"],
        entities=[
            {"name": "中国科学院物理研究所", "role": "buyer", "track": "academic"},
        ],
        notes=("2026-11-25 抓取时官方页面返回 HTTP 403（直开不稳定），未取得原文正文。"
               "本夹具为人工转录：只记录 业务设计 §3.5 对同一条公告已记录的事实"
               "（项目编号、第二次招标、中标公告日期与金额），不补写公告中未记录的中标人、型号或验收状态。"
               "用时须回官网复核同包后续更正与有效状态。"),
        transcription_note=("来源：材料领域潜在商业客户发掘 Agent 设计方案.md §3.5 公开事件表；"
                            "URL 与日期同表；未直接读取官方页面。"),
        http_status=403,
        content_type="text/html",
    )
    updated = update_existing_meta(event)
    if updated:
        return
    text = (
        "【手工转录夹具】来源：中国政府采购网（ccgp.gov.cn）中标公告页；"
        "抓取日 2026-11-25 官方页面返回 HTTP 403，未能直读原文。\n"
        "公告标题：中国科学院物理研究所高通量自动化X射线衍射仪采购项目中标公告。\n"
        "公告发布日期：2026-06-24。\n"
        "公告类型：中标公告。\n"
        "项目编号：OITC-G260571611。\n"
        "采购阶段：第二次招标的中标结果公告。\n"
        "金额：120 万元。\n"
        "转录依据：业务设计方案 §3.5 公开记录表对该公告的记录；不包含中标人、设备型号、"
        "验收状态等 业务设计未记录的信息。\n"
    )
    write_event(event, text)


def update_existing_meta(event: Event) -> bool:
    """Keep the captured meta.json (with fetch facts) but refresh transcription notes."""
    directory = _scene_dir(event)
    meta_path = directory / "meta.json"
    if not meta_path.exists():
        return False
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for key in ("title", "notes", "transcription_note", "keywords", "entities",
                "access_level", "http_status"):
        meta[key] = getattr(event, key)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8", newline="\n")
    print(f"[fixture] {event.event_id}: existing meta refreshed")
    return True


# --------------------------------------------------------------------------- #
# 2. Beijing Technology and Business University shared-instrument notice
# --------------------------------------------------------------------------- #
def capture_btbu() -> None:
    status, raw, ctype = fetch("https://www.btbu.edu.cn/pub/bjgsdx/xygg/a8da59fcea6c4049a98fdfbfdacf4f52.htm")
    event = Event(
        event_id="PE-BTBU-2025-02-06",
        source_id="S08",
        url="https://www.btbu.edu.cn/pub/bjgsdx/xygg/a8da59fcea6c4049a98fdfbfdacf4f52.htm",
        publisher="北京工商大学",
        title="大型仪器设备共享中心X射线衍射仪开放试运行通知",
        doc_type="facility_notice",
        publish_date="2025-02-06",
        event_date="2025-02-10",
        access_level="full_text",
        source_family="btbu:facility-center:xrd-trial",
        language="zh",
        keywords=["北京工商大学", "X射线衍射仪", "XRD", "共享中心", "试运行", "预约", "送样",
                  "大型仪器设备共享中心"],
        entities=[{"name": "北京工商大学", "role": "publisher", "track": "academic"}],
        notes="校级共享中心通知：拟于 2 月 10 日对校内开放试运行，送样须至少提前 3 天预约。"
              "预约规则只证明规则，不能当作实际积压或某位 PI 自有仪器。",
        http_status=status, content_type=ctype,
    )
    if status != 200 or not raw:
        # keep any previously captured fixture
        if update_existing_meta(event):
            return
        raise SystemExit(f"BTBU fetch failed: {status}")
    blocks = html_to_blocks(raw)
    title_idx = _find_first(blocks, ("大型仪器", "共享中心"))
    body = blocks[title_idx:] if title_idx is not None else blocks
    body = [b for b in body if len(b) > 1]
    # trim common boilerplate tail
    text = "\n".join(body[:120])
    write_event(event, text, raw)


# --------------------------------------------------------------------------- #
# 3. Wanhua Chemical annual report (CNINFO PDF excerpt)
# --------------------------------------------------------------------------- #
def capture_wanhua() -> None:
    url = "https://static.cninfo.com.cn/finalpage/2026-04-21/1225130793.PDF"
    status, raw, ctype = fetch(url, timeout=90)
    event = Event(
        event_id="PE-CNINFO-2026-04-21-WANHUA",
        source_id="S11",
        url=url,
        publisher="巨潮资讯（万华化学 2025 年年度报告）",
        title="万华化学 2025 年年度报告（节选：高通量自动化平台与研发投入）",
        doc_type="annual_report",
        publish_date="2026-04-21",
        event_date="2025-12-31",
        access_level="article_text",
        source_family="cninfo:1225130793:2025-annual",
        language="zh",
        keywords=["万华化学", "高通量", "自动化平台", "研发投入", "研发费用", "营业收入"],
        entities=[{"name": "万华化学集团股份有限公司", "role": "issuer", "track": "industry"}],
        notes=("年报披露两大高通量自动化平台上线与集团全年研发投入，作用域首先是集团披露；"
               "未分配到具体基地的仪器预算，不能据此给基地购买力或新购意愿计分。"),
        http_status=status, content_type=ctype,
    )
    if status != 200 or not raw:
        if update_existing_meta(event):
            return
        raise SystemExit(f"Wanhua PDF fetch failed: {status}")
    sys.path.insert(0, str(ROOT / ".tools" / "pylibs"))
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("pypdf is required for PDF capture: " + str(exc))
    import io

    reader = PdfReader(io.BytesIO(raw))
    pages = []
    wanted = []
    for index, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").replace("\u3000", " ")
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{2,}", "\n", text).strip()
        pages.append((index, text))
        if any(k in text for k in ("高通量", "研发投入", "研发费用", "营业收入")):
            wanted.append(index)
    keep: list[int] = []
    for index in wanted[:12]:
        keep.extend(range(max(1, index - 1), min(len(pages), index + 1) + 1))
    keep = sorted(set(keep))[:24]
    chunks = []
    for index, text in pages:
        if index in keep:
            chunks.append(f"=== p{index} ===\n{text}")
    write_event(event, "\n\n".join(chunks), raw)


# --------------------------------------------------------------------------- #
# 4. Nature paper + university news (same research event)
# --------------------------------------------------------------------------- #
NATURE_URL = "https://www.nature.com/articles/s41586-024-08173-7"
LIVERPOOL_URL = ("https://news.liverpool.ac.uk/2024/11/06/"
                 "ai-driven-mobile-robots-team-up-to-tackle-chemical-synthesis/")


def capture_nature() -> None:
    status, raw, ctype = fetch(NATURE_URL)
    event = Event(
        event_id="PE-NATURE-2024-11-06",
        source_id="S03",
        url=NATURE_URL,
        publisher="Nature",
        title="Autonomous mobile robots for exploratory synthetic chemistry",
        doc_type="paper",
        publish_date="2024-11-06",
        event_date="2024-11-06",
        access_level="article_text",
        source_family="doi:10.1038/s41586-024-08173-7",
        language="en",
        keywords=["modular robotic", "mobile robot", "autonomous", "synthesis", "characterization",
                  "materials", "workflow", "feedback"],
        entities=[{"name": "University of Liverpool", "role": "author_affiliation",
                   "track": "academic"}],
        related_event_ids=["PE-LIVERPOOL-2024-11-06"],
        notes=("论文与大学新闻属同一研究事件，不能叠加成两类独立购买意愿证据；"
               "仅作接口核对标杆，不构成采购意向。"),
        http_status=status, content_type=ctype,
    )
    if status != 200 or not raw:
        if update_existing_meta(event):
            return
        raise SystemExit(f"Nature fetch failed: {status}")
    blocks = html_to_blocks(raw)
    selected: list[str] = []
    for block in blocks:
        low = block.lower()
        if any(k in low for k in ("modular robotic", "mobile robot", "autonomous", "robotic workflow",
                                  "synthesis", "characteris", "sample", "feedback", "abstract")):
            if 30 <= len(block) <= 4000:
                selected.append(block)
    if not selected:
        selected = [b for b in blocks if 60 <= len(b) <= 2000][:40]
    text = "\n".join(selected[:80])
    write_event(event, text, raw)


def capture_liverpool() -> None:
    status, raw, ctype = fetch(LIVERPOOL_URL)
    event = Event(
        event_id="PE-LIVERPOOL-2024-11-06",
        source_id="S03",
        url=LIVERPOOL_URL,
        publisher="University of Liverpool News",
        title="AI-driven mobile robots team up to tackle chemical synthesis",
        doc_type="news",
        publish_date="2024-11-06",
        event_date="2024-11-06",
        access_level="full_text",
        source_family="doi:10.1038/s41586-024-08173-7",
        language="en",
        keywords=["Liverpool", "mobile robots", "chemical synthesis", "AI", "autonomous",
                  "materials", "robot"],
        entities=[{"name": "University of Liverpool", "role": "publisher", "track": "academic"}],
        related_event_ids=["PE-NATURE-2024-11-06"],
        notes="大学发布稿与 Nature 论文指向同一次研究，不构成独立第二来源。",
        http_status=status, content_type=ctype,
    )
    if status != 200 or not raw:
        if update_existing_meta(event):
            return
        raise SystemExit(f"Liverpool fetch failed: {status}")
    blocks = html_to_blocks(raw)
    start = _find_first(blocks, ("mobile robots", "chemical synthesis", "AI"))
    body = blocks[start:] if start is not None else blocks
    body = [b for b in body if len(b) > 1][:80]
    write_event(event, "\n".join(body), raw)


# --------------------------------------------------------------------------- #
# 5. Index records for one DOI (same original event, two entries)
# --------------------------------------------------------------------------- #
def capture_index_records() -> None:
    doi = "10.1038/s41586-024-08173-7"
    status, raw, ctype = fetch(f"https://api.openalex.org/works/https://doi.org/{doi}")
    if status == 200 and raw:
        data = json.loads(raw)
        text = "\n".join([
            f"索引记录：OpenAlex（source S03）",
            f"标题：{data.get('title') or data.get('display_name')}",
            f"DOI：{data.get('doi')}",
            f"类型：{data.get('type')}",
            f"出版日：{data.get('publication_date')}",
            f"作者数：{len(data.get('authorships') or [])}",
            f"期刊：{(data.get('primary_location') or {}).get('source', {}) and (data.get('primary_location') or {}).get('source', {}).get('display_name')}",
            f"被引次数：{data.get('cited_by_count')}",
            f"开放获取：{(data.get('open_access') or {}).get('is_oa')}",
        ])
        event = Event(
            event_id="PE-INDEX-OPENALEX-08173",
            source_id="S03",
            url=f"https://api.openalex.org/works/https://doi.org/{doi}",
            publisher="OpenAlex",
            title="OpenAlex index record for the Liverpool modular robotic workflow paper",
            doc_type="paper",
            publish_date=data.get("publication_date"),
            event_date=data.get("publication_date"),
            access_level="index",
            source_family=f"doi:{doi}",
            language="en",
            keywords=["modular robotic", "Liverpool", "openalex", doi],
            entities=[{"name": "University of Liverpool", "role": "indexed_affiliation",
                       "track": "academic"}],
            related_event_ids=["PE-NATURE-2024-11-06", "PE-LIVERPOOL-2024-11-06",
                               "PE-INDEX-CROSSREF-08173"],
            notes="同一 DOI 的第二个索引入口：只保留入口与原始事件，不增加独立来源数。",
            http_status=status, content_type=ctype,
        )
        write_event(event, text, raw)

    status, raw, ctype = fetch(f"https://api.crossref.org/works/{doi}")
    if status == 200 and raw:
        data = json.loads(raw).get("message", {})
        text = "\n".join([
            "索引记录：Crossref（source S04）",
            f"标题：{(data.get('title') or [''])[0]}",
            f"DOI：{data.get('DOI')}",
            f"类型：{data.get('type')}",
            f"出版日：{(data.get('published') or {}).get('date-parts')}",
            f"作者数：{len(data.get('author') or [])}",
            f"期刊：{(data.get('container-title') or [''])[0]}",
            f"出版社：{data.get('publisher')}",
        ])
        event = Event(
            event_id="PE-INDEX-CROSSREF-08173",
            source_id="S04",
            url=f"https://api.crossref.org/works/{doi}",
            publisher="Crossref",
            title="Crossref metadata record for the Liverpool modular robotic workflow paper",
            doc_type="paper",
            publish_date="2024-11-06",
            event_date="2024-11-06",
            access_level="metadata",
            source_family=f"doi:{doi}",
            language="en",
            keywords=["modular robotic", "Liverpool", "crossref", doi],
            entities=[{"name": "University of Liverpool", "role": "indexed_affiliation",
                       "track": "academic"}],
            related_event_ids=["PE-NATURE-2024-11-06", "PE-LIVERPOOL-2024-11-06",
                               "PE-INDEX-OPENALEX-08173"],
            notes="同一 DOI 的第二个索引入口：只保留入口与原始事件，不增加独立来源数。",
            http_status=status, content_type=ctype,
        )
        write_event(event, text, raw)


def _find_first(blocks: list[str], needles: tuple[str, ...]) -> int | None:
    for index, block in enumerate(blocks):
        low = block.lower()
        if any(needle.lower() in low for needle in needles):
            return index
    return None


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    capture_ccgp_award()
    capture_btbu()
    capture_wanhua()
    capture_nature()
    capture_liverpool()
    capture_index_records()
    print("done")


if __name__ == "__main__":
    main()
