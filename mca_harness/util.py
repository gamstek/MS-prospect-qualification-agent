"""Deterministic helpers: dates, digests, ids, text normalisation, I/O.

Everything that influences a score or a decision must be reproducible from the
frozen inputs.  That is why all date arithmetic lives here (and is unit
tested), ids are content-addressed or sequence-allocated through the ledger,
and no function in this module reads the wall clock implicitly: callers pass
``now``/``cutoff`` explicitly, except for the two documented audit helpers.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

ISO_DATE = "%Y-%m-%d"
ISO_DATETIME = "%Y-%m-%dT%H:%M:%S"
TZ_SHANGHAI = "Asia/Shanghai"

_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")
_QUOTES = {
    ord("\u2018"): "'", ord("\u2019"): "'", ord("\u201a"): "'",
    ord("\u201c"): '"', ord("\u201d"): '"', ord("\u201e"): '"',
}
_SPACES = re.compile(r"\s+")
_WS_OR_PUNCT = re.compile(r"[\s\u3000]+")
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_DATE_TEXT = re.compile(r"(20\d{2})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})")
_PROJECT_REF = re.compile(
    r"(?:项目编号|招标编号|采购编号|标包号|包号|合同编号|项目号)[:：]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9\-_/.（）()]{2,40})"
)
_PROCUREMENT_PROJECT_REF = re.compile(
    r"(?<!代理)(?:项目编号|采购编号|招标编号|标段编号)\s*[:：]\s*"
    r"([\u4e00-\u9fffA-Za-z()_/-]{0,36}\d[0-9A-Za-z_./-]{2,32}(?:号)?)")


# --------------------------------------------------------------------------- #
# time
# --------------------------------------------------------------------------- #
def utc_now() -> _dt.datetime:
    """Audit-only helper: the single place where the wall clock is read."""
    return _dt.datetime.now(_dt.timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime(ISO_DATETIME) + "Z"


def parse_date(value: str | _dt.date | _dt.datetime | None) -> _dt.date | None:
    """Parse the date formats seen in public sources (ISO, CN, slash)."""
    if value is None or value == "":
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("/", "-").replace(".", "-").replace("年", "-").replace("月", "-").replace("日", "")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if m:
        try:
            return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{4})-(\d{1,2})$", text)
    if m:
        try:
            return _dt.date(int(m.group(1)), int(m.group(2)), 1)
        except ValueError:
            return None
    return None


def parse_datetime(value: str | _dt.datetime | None) -> _dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, _dt.datetime):
        return value
    text = str(value).strip().replace("Z", "+00:00")
    for fmt in (ISO_DATETIME, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return _dt.datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        return _dt.datetime.fromisoformat(text)
    except ValueError:
        return None


def iso_date(value: str | _dt.date | _dt.datetime | None) -> str | None:
    parsed = parse_date(value)
    return parsed.strftime(ISO_DATE) if parsed else None


def iso_datetime(value: str | _dt.datetime | None) -> str | None:
    parsed = parse_datetime(value)
    return parsed.strftime(ISO_DATETIME) if parsed else None


def add_months(value: _dt.date, months: int) -> _dt.date:
    """Calendar-month arithmetic with day clamping (2026-03-31 - 1m = 2026-02-28)."""
    year = value.year + (value.month - 1 + months) // 12
    month = (value.month - 1 + months) % 12 + 1
    for day in range(value.day, 0, -1):
        try:
            return _dt.date(year, month, day)
        except ValueError:
            continue
    raise ValueError(f"cannot shift {value} by {months} months")


def window_start(cutoff: _dt.date, months: int) -> _dt.date:
    """Both endpoints inclusive: 2026-11-25 minus 36m = 2023-11-25."""
    return add_months(cutoff, -months)


def in_window(value: _dt.date | None, cutoff: _dt.date, months: int) -> bool:
    if value is None:
        return False
    start = window_start(cutoff, months)
    return start <= value <= cutoff


def months_between(earlier: _dt.date, later: _dt.date) -> int:
    """Whole calendar months between two dates (used for recency ranking)."""
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def date_or_none(value: Any) -> _dt.date | None:
    try:
        return parse_date(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# digests and canonical JSON
# --------------------------------------------------------------------------- #
def canonical_json(obj: Any) -> str:
    """Stable JSON used for digests and idempotency keys."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (_dt.date, _dt.datetime)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    raise TypeError(f"not JSON serialisable: {type(obj)!r}")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def digest_obj(obj: Any) -> str:
    return sha256_text(canonical_json(obj))


def short_hash(value: str, length: int = 16) -> str:
    return sha256_text(value)[:length]


def make_id(prefix: str, *parts: Any, length: int = 16) -> str:
    """Content-addressed id: ``PREFIX-<hash>``. Stable across processes."""
    payload = "|".join("" if p is None else str(p) for p in parts)
    return f"{prefix}-{short_hash(payload, length)}"


def format_seq_id(prefix: str, seq: int, width: int = 5) -> str:
    return f"{prefix}-{seq:0{width}d}"


# --------------------------------------------------------------------------- #
# text normalisation / quote matching
# --------------------------------------------------------------------------- #
def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def norm_text(text: str) -> str:
    """Normalise for display/storage: NFKC, unified punctuation, single spaces."""
    value = nfkc(text)
    value = value.translate(_DASHES).translate(_QUOTES)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = _SPACES.sub(" ", value)
    return value.strip()


def norm_for_match(text: str) -> str:
    """Whitespace-insensitive normal form used to check a quote exists in a doc.

    CJK text is routinely line-wrapped by PDF/HTML extraction; comparing with
    whitespace removed (and NFKC applied) keeps the check meaningful without
    weakening it into a fuzzy match.
    """
    value = nfkc(text)
    value = value.translate(_DASHES).translate(_QUOTES)
    value = _WS_OR_PUNCT.sub("", value)
    # unify the most common punctuation variants that carry no meaning
    for a, b in (("\u00a0", ""), ("\ufeff", ""), ("\u200b", "")):
        value = value.replace(a, b)
    return value


@dataclass(frozen=True)
class QuoteMatch:
    found: bool
    start: int  # position in the *normalised* text
    end: int
    normalized_quote: str

    def locator_hint(self, text: str, window: int = 60) -> str:
        """Return a short display locator around the match in the raw text."""
        if not self.found:
            return ""
        # map normalised offset back in an approximate way: use raw search of a
        # short slice of the quote
        norm_q = self.normalized_quote
        probe = norm_q[: min(24, len(norm_q))]
        if not probe:
            return ""
        raw_probe = probe
        pos = norm_for_match(text).find(probe)
        if pos < 0:
            return ""
        # binary search the raw index that normalises to ``pos``
        lo, hi = 0, len(text)
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if len(norm_for_match(text[:mid])) < pos:
                lo = mid + 1
            else:
                best = mid
                hi = mid - 1
        begin = max(0, best - window // 2)
        return norm_text(text[begin: best + len(raw_probe) + window])


def find_quote(quote: str, text: str) -> QuoteMatch:
    nq = norm_for_match(quote)
    nt = norm_for_match(text)
    if not nq:
        return QuoteMatch(False, -1, -1, nq)
    idx = nt.find(nq)
    return QuoteMatch(idx >= 0, idx, idx + len(nq), nq)


def count_occurrences(needle: str, haystack: str) -> int:
    nq, nt = norm_for_match(needle), norm_for_match(haystack)
    if not nq:
        return 0
    return nt.count(nq)


def clip(text: str, limit: int = 160) -> str:
    value = norm_text(text)
    return value if len(value) <= limit else value[: limit - 1] + "…"


# --------------------------------------------------------------------------- #
# URLs and sources
# --------------------------------------------------------------------------- #
def domain_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def official_cn_domain_rank(url: str) -> int:
    host = domain_of(url)
    if host == "cas.cn" or host.endswith(".cas.cn"):
        return 2
    for rank, suffix in enumerate(("gov.cn", "edu.cn", "ac.cn")):
        if host == suffix or host.endswith(f".{suffix}"):
            return rank
    return 3


def url_key(url: str) -> str:
    """Normalise a URL for identity comparison (scheme/host case, trailing /)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    path = parts.path.rstrip("/") or "/"
    host = (parts.hostname or "").lower()
    key = f"{parts.scheme.lower()}://{host}{path}"
    if host in {"gdzbcg.com.cn", "www.gdzbcg.com.cn"} and path == "/display.php":
        ids = parse_qs(parts.query).get("id", [])
        if len(ids) == 1 and re.fullmatch(r"[0-9]+", ids[0]):
            key += f"?id={ids[0]}"
    notice = guangdong_trade_notice_url(url)
    if notice:
        key += f"#{notice['noticeId'].lower()}"
    return key


def guangdong_trade_notice_url(url: str) -> dict[str, str]:
    """Validate the public Guangdong trading portal's project detail link."""
    try:
        url_parts = urlsplit(url)
    except ValueError:
        return {}
    if (url_parts.scheme != "https" or url_parts.netloc != "ygp.gdzwfw.gov.cn"
            or url_parts.path.rstrip("/") != "/ggzy-portal"):
        return {}
    route, _, query = url_parts.fragment.partition("?")
    match = re.fullmatch(r"/(44\d{4})/new/jygg/(v3)/(A)", route)
    if not match:
        return {}
    fields = parse_qs(query)
    validators = {"noticeId": r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}",
                  "projectCode": r"E\d{18,22}", "bizCode": r"3C\d{2}",
                  "siteCode": r"44\d{4}", "classify": r"A\d{2}", "nodeId": r"\d{15,25}"}
    result = {}
    for key, pattern in validators.items():
        value = fields.get(key, [])
        if key == "nodeId" and not value:
            continue
        if len(value) != 1 or not re.fullmatch(pattern, value[0]):
            return {}
        result[key] = value[0]
    if result["siteCode"] != match[1]:
        return {}
    result.update(version=match[2], tradingType=match[3])
    return result


def safe_name(value: str, limit: int = 60) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", value)
    return cleaned[:limit].strip("_") or "unnamed"


# --------------------------------------------------------------------------- #
# filesystem I/O
# --------------------------------------------------------------------------- #
def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_json(path: str | Path) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: str | Path, obj: Any, *, indent: int = 2) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=indent, default=_json_default)
        fh.write("\n")
    os.replace(tmp, p)
    return p


def load_text(path: str | Path) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def write_text(path: str | Path, text: str) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, p)
    return p


def read_jsonl(path: str | Path) -> list[dict]:
    rows: list[dict] = []
    p = Path(path)
    if not p.exists():
        return rows
    with open(p, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def append_jsonl(path: str | Path, row: Mapping[str, Any]) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    with open(p, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(canonical_json(dict(row)) + "\n")


# --------------------------------------------------------------------------- #
# small collection helpers
# --------------------------------------------------------------------------- #
def as_tuple(value: Any) -> tuple:
    if value is None:
        return ()
    if isinstance(value, tuple):
        return value
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Iterable):
        return tuple(value)
    return (value,)


def as_dict(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def unique(items: Iterable[Any], key=None) -> list[Any]:
    seen: set = set()
    out: list[Any] = []
    for item in items:
        k = key(item) if key else item
        if k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def chunked(items: Sequence[Any], size: int) -> list[list[Any]]:
    return [list(items[i: i + size]) for i in range(0, len(items), size)]


def first_non_empty(*values: Any) -> Any:
    for value in values:
        if value is not None and value != "" and value != []:
            return value
    return None


def to_jsonable(obj: Any) -> Any:
    """Convert dataclasses/enums/dates/tuples to JSON-ready values.

    Thin lazy wrapper around :func:`mca_harness.domain.to_jsonable` so small
    helpers can serialise view objects without importing the domain module at
    import time (which would create a cycle).
    """
    from .domain import to_jsonable as _to_jsonable

    return _to_jsonable(obj)


# --------------------------------------------------------------------------- #
# privacy and business extraction helpers
# --------------------------------------------------------------------------- #
def redact_pii(text: str) -> str:
    """Mask private mobile numbers and e-mail addresses before persistence.

    The policy disallows storing private phone numbers / personal e-mail even
    when they appear on a public page.  A public notice's *fact* stays readable,
    only the personal contact string is masked.
    """
    if not text:
        return text

    def _phone(match: re.Match) -> str:
        value = match.group(0)
        return value[:3] + "****" + value[-4:]

    def _email(match: re.Match) -> str:
        local, domain = match.group(0).split("@", 1)
        return (local[:2] if len(local) > 2 else local[:1]) + "***@" + domain

    return _EMAIL.sub(_email, _PHONE.sub(_phone, text))


def contains_pii(text: str) -> bool:
    return bool(_PHONE.search(text or "") or _EMAIL.search(text or ""))


def public_event_text(value: Any, limit: int = 160) -> str:
    """Keep an untrusted event description readable on a single terminal line."""
    if not isinstance(value, str) or limit <= 0:
        return ""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    text = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    text = re.sub(r"\b(?:sk-[\w-]{8,}|bearer\s+[\w.~+/=-]{8,})\b", "[已遮蔽]", text, flags=re.I)
    text = re.sub(r"\b([\w-]*(?:api[_ -]?key|access[_ -]?token|secret|password))\s*[:=]\s*"
                  r"(?:\"[^\"]*\"|'[^']*'|[^\s,，。;；]+)", r"\1=[已遮蔽]", text, flags=re.I)
    text = redact_pii(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


_SUMMARY_BOUNDARY = re.compile(
    r"""(?P<sentence>[。！？?!]|(?<!\.)\.(?=\s|$|[”’"』」）)\]]))[”’"』」）)\]]*"""
    r"|(?P<clause>[；;])"
)
_SUMMARY_OPEN_END = re.compile(
    r"(?:[,，:：、；;…]|\.{3,}|[,，；;]\s*(?:则|便|就|故)"
    r"|(?:例如|比如|因为|但是|并且|以及|同时|如果|以便|的|与|而|并|或)"
    r"|\b(?:and|or|because|from|of|the|to|with))$",
    re.IGNORECASE,
)
_SUMMARY_PREDICATE_END = re.compile(r"(?<![但凡就])是[\u3400-\u9fff]{1,12}的$")


def complete_event_summary(value: object, limit: int) -> str:
    """Retain the complete part of an explanation without inventing its missing tail."""
    text = public_event_text(value, limit)
    if not _SUMMARY_OPEN_END.search(text) or _SUMMARY_PREDICATE_END.search(text):
        return text
    boundary = next(reversed(tuple(_SUMMARY_BOUNDARY.finditer(text))), None)
    if boundary is None:
        return ""
    if boundary.group("sentence"):
        return text[:boundary.end()].strip()
    prefix = text[:boundary.start()].strip()
    if not prefix:
        return ""
    return prefix + ("。" if has_cjk(prefix) else ".")


def has_cjk(text: str) -> bool:
    return bool(_CJK.search(text or ""))


def extract_deadline(text: str) -> str | None:
    """Extract an explicit deadline date (ISO) from a notice-like text.

    Only dates that appear near a deadline keyword are returned; a bare date in
    a news paragraph must not be interpreted as a bid deadline.
    """
    raw = nfkc(text or "")
    deadlines: set[str] = set()
    corrections: set[str] = set()
    for part in re.split(r"[。；;\n]", raw):
        keyword = re.search(r"截止(?:日期|时间)?", part)
        if not keyword:
            continue
        clause = part[keyword.end():]
        correction = re.search(r"变更为|调整为|更正为|现为|改为|顺延至|延期至|延至|延期到", clause)
        if correction:
            clause = clause[correction.end():]
        match = _DATE_TEXT.search(clause[:80])
        if match:
            day = iso_date("-".join(match.groups()))
            if day:
                (corrections if correction else deadlines).add(day)
    dates = corrections or deadlines
    return next(iter(dates)) if len(dates) == 1 else None


def deadline_state(deadline: str | None, cutoff: str | None) -> str:
    day, reference = parse_date(deadline), parse_date(cutoff)
    if day is None or reference is None:
        return "unknown"
    if day < reference:
        return "expired"
    if day == reference:
        return "due_today"
    return "upcoming"


def citations_match_project_ref(passages: Iterable[str], reference: str | None) -> bool:
    normalized = nfkc(reference or "").strip()
    if not normalized:
        return False
    pattern = rf"(?<![A-Za-z0-9_/-]){re.escape(normalized)}(?![A-Za-z0-9_/-])"
    return any(re.search(pattern, nfkc(passage), flags=re.IGNORECASE) for passage in passages)


def extract_project_ref(text: str) -> str | None:
    """Extract a project / lot identifier such as ``OITC-G260571611``."""
    match = _PROJECT_REF.search(nfkc(text or ""))
    if not match:
        return None
    return match.group(1).strip().rstrip("，。；;、")


def procurement_project_refs(text: str) -> list[str]:
    """Read the notice's labeled project references, excluding agency references."""
    return distinct_ordered(_PROCUREMENT_PROJECT_REF.findall(nfkc(text)))



def now_filename_stamp() -> str:
    return utc_now().strftime("%Y%m%dT%H%M%SZ")


def distinct_ordered(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def to_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def contains_any(haystack: str, needles: Iterable[str]) -> bool:
    text = nfkc(haystack).lower()
    return any(n and n.lower() in text for n in needles)


def split_terms(text: str) -> list[str]:
    """Split a bilingual query template on the documented ``/`` separator."""
    if not text:
        return []
    return [part.strip() for part in re.split(r"[/／]", text) if part.strip()]
