"""Resolve listed-company search aliases from issuer records already in the ledger."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping
from urllib.parse import SplitResult, parse_qs, urlsplit

from .. import util
from ..domain import ObsStatus, ToolObservation


_STOCK_CODE = re.compile(r"([0-9]{6})(?:\.(?:SZ|SH|BJ))?", re.I)
_ALIAS = re.compile(r"(?:\*?ST)?[\u3400-\u9fffA-Z0-9]{2,16}", re.I)
_CNINFO_ARCHIVE = re.compile(r"/finalpage/\d{4}-\d{2}-\d{2}/\d+\.pdf", re.I)
_DISCLOSURE_PATHS = {
    "www.cninfo.com.cn": ("/new/disclosure/detail",),
    "irm.cninfo.com.cn": ("/ircs/question/questiondetail",),
    "disc.szse.cn": ("/disc/disk03/finalpage/",),
    "disc.static.szse.cn": ("/disc/disk03/finalpage/",),
    "static.sse.com.cn": ("/disclosure/listedinfo/announcement/",),
}
_CODE_FIELDS = frozenset({"stockcode", "seccode", "securitycode", "symbol"})
_LABELLED_CODE = re.compile(r"(?:股票代码|证券代码|stock\s+code)\s*[:：]?\s*([0-9]{6})(?!\d)", re.I)


@dataclass(frozen=True)
class SecuritiesAlias:
    short_name: str
    stock_code: str
    proof_url: str


@dataclass(frozen=True)
class SecuritiesDiscovery:
    kind: str
    official_query: str = ""


def _url(url: str) -> SplitResult | None:
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.hostname and not parsed.username
                and not parsed.password and parsed.port in {None, 443}):
            return parsed
    except ValueError:
        pass
    return None


def verified_securities_alias(entity: Mapping, observations: Iterable[ToolObservation]) -> SecuritiesAlias | None:
    """Require a same-ticker CNINFO record from the issuer's opportunity ledger."""
    attrs = entity.get("attrs") or {}
    code = _STOCK_CODE.fullmatch(str(attrs.get("stock_code") or "").strip())
    legal_name = util.norm_for_match(str(entity.get("canonical_name") or "")).casefold()
    if not code or not legal_name:
        return None
    ticker = code.group(1)
    aliases: dict[str, SecuritiesAlias] = {}
    for observation in observations:
        if observation.tool != "search_records":
            continue
        if (observation.status != ObsStatus.OK
                and (observation.per_source.get("S11") or {}).get("status") != ObsStatus.OK):
            continue
        for item in observation.items:
            if (item.source_id != "S11" or item.identifiers.get("provider") != "cninfo"
                    or item.identifiers.get("stock_code") != ticker):
                continue
            if not (url := _url(item.url)) or url.hostname != "static.cninfo.com.cn":
                continue
            if not _CNINFO_ARCHIVE.fullmatch(url.path):
                continue
            name = util.nfkc(item.publisher).strip()
            folded = name.casefold()
            core = re.sub(r"^\*?st(?=[\u3400-\u9fff])|(?<=[\u3400-\u9fff])[ab]$", "", folded)
            if (_ALIAS.fullmatch(name) and name != "巨潮资讯" and util.has_cjk(core)
                    and core in legal_name and folded != legal_name):
                aliases.setdefault(folded, SecuritiesAlias(name, ticker, item.url))
    return next(iter(aliases.values())) if len(aliases) == 1 else None


def securities_discovery_candidate(alias: SecuritiesAlias, url: str, title: str,
                                   snippet: str = "") -> SecuritiesDiscovery | None:
    """Admit official issuer documents for reading and keep media titles as navigation."""
    parsed = _url(url)
    if not parsed:
        return None
    headline = util.nfkc(title).strip()
    summary = util.nfkc(snippet)
    name = re.escape(alias.short_name)
    leading_code = re.match(rf"^{name}\s*\(\s*(?:(?:SZ|SH|BJ)[.\s]*)?([0-9]{{6}})"
                            r"(?:\.(?:SZ|SH|BJ))?\s*\)", headline, re.I)
    subject = re.match(rf"^(?:{name}\s*:|【{name}】|\[{name}\])", headline, re.I) or leading_code
    labelled_name = re.search(rf"(?:股票简称|证券简称)\s*:?\s*{name}(?:[\s,;:.]|$)", summary, re.I)
    if not (subject or labelled_name):
        return None

    official_path = (
        parsed.hostname == "static.cninfo.com.cn" and _CNINFO_ARCHIVE.fullmatch(parsed.path)
        or any(parsed.path.casefold().startswith(path) if path.endswith("/")
               else parsed.path.casefold() == path for path in _DISCLOSURE_PATHS.get(parsed.hostname, ()))
    )
    public_codes = set(_LABELLED_CODE.findall(f"{headline}\n{summary}"))
    if leading_code:
        public_codes.add(leading_code.group(1))
    if official_path:
        for field, values in parse_qs(parsed.query).items():
            if field.casefold() in _CODE_FIELDS:
                public_codes.update(m.group(1) for value in values if (m := _STOCK_CODE.fullmatch(value)))
    if public_codes - {alias.stock_code}:
        return None
    if official_path and public_codes == {alias.stock_code}:
        return SecuritiesDiscovery("official_original")
    if subject:
        topic = headline[subject.end():].split("|", 1)[0].strip(" :")
        if topic:
            return SecuritiesDiscovery("navigation_only", f"{alias.short_name} {alias.stock_code} {topic[:48]} 互动易 公告")
    return None
