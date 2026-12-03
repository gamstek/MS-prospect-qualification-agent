"""Evidence from the public file of one independently identified procurement lot."""

import re
from decimal import Decimal

from .. import util
from ..domain import AccessLevel, ClaimProposal, Dimension, DocType, Support
from ..tools.connectors.procurement import procurement_attachment_binding, procurement_buyer_ref
from ..tools.connectors.project_trace import project_publisher
from ..tools.procurement_attachments import attachment_role


_MONEY = re.compile(r"(?P<label>预算金额/最高投标限价|最高(?:投标)?限价|采购预算(?:金额)?|预算金额|专项预算|"
                    r"成交总(?:价|金额)|成交金额|中标金额|合同金额)\s*[:：]\s*(?P<currency>人民币|CNY|[¥￥])?\s*"
                    r"(?P<value>[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?\s*(?P<unit>亿元|万元|元)?"
                    r"(?![0-9,.%％])", re.I)
_FUNDS = re.compile(r"资金(?:来源|落实情况)[^。；;\n]{0,80}(?:企业自筹|资金已落实|专项财政资金)")
_INTERFACE = re.compile(r"4\s*[-~～–—至]\s*20\s*mA|(?<![A-Za-z])HART(?![A-Za-z])|"
                        r"RS[-\s]?485|RS[-\s]?232|Modbus(?:\s*(?:TCP|RTU))?|OPC\s*UA|PROFINET|EtherNet/IP", re.I)
_INTERFACE_CONTEXT = re.compile(r"接口|通讯|通信|通信协议|数据传输|输出|信号|协议|\b(?:interface|communication|output|protocol)\b", re.I)
_DOCUMENT_TEMPLATE = re.compile(r"模板|样例|样本|填写说明")
_DELIVERED = re.compile(r"(?:交付|到货|履约|设备|安装)验收(?:结论|结果)?\s*[:：为]\s*(?:通过|合格)"
                        r"|(?:交付|到货|履约|设备|安装)(?:已经|已)通过验收|(?:同意|准予)通过(?:交付|到货|履约|设备|安装)验收")
_CERTIFICATE = re.compile(r"(?:校准|检定|检校)?证书(?:编号|号码|号)\s*[:：]\s*(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9/-]{4,}")
_RUNTIME = re.compile(r"(?:实际运行|累计运行|连续运行|实测运行)\s*(?:时长)?\s*[:：]?\s*\d+(?:\.\d+)?\s*(?:小时|天)")
_PLANNED = re.compile(r"应当|应由|应提供|须|需提供|(?:拟|计划|预计|要求)(?:.{0,12})(?:验收|检定|校准|运行)|"
                      r"验收后|验收合格后|运行前|不合格|未通过|不予|样例|模板|示例|如果|假如|(?:乙方|投标人)应")


def _locator(ids, start, end, label):
    for i, (left, right) in enumerate(ids.get("pdf_page_ranges") or (), 1):
        if left <= start and end <= right:
            return f"PDF 第 {i} 页"
    return label


def _belongs(document, text, opportunity, config, documents, text_for):
    ids = document.identifiers or {}
    key = lambda value: util.norm_for_match(str(value or "")).casefold()
    expected = (key(opportunity.buyer), key(opportunity.project_ref))
    if not all(expected):
        return False
    if ids.get("procurement_attachment"):
        return (key(ids.get("buyer")), key(ids.get("project_ref"))) == expected
    if document.source_id in {"S34", "S35", "S37", "S42"}:
        binding = procurement_attachment_binding(document, text, documents=documents, text_for=text_for)
        return bool(binding and (key(binding[0]), key(binding[1])) == expected)
    if document.source_id != "S29" or not project_publisher(document.url, config.policy):
        return False
    binding = procurement_buyer_ref(text)
    return bool(binding and tuple(map(key, binding)) == expected)


def lot_interface_requirement_fact(document, text, opportunity, config, *, documents, text_for):
    """Preserve a published interface requirement on the source lot at the lowest integration anchor."""
    ids = document.identifiers or {}
    if (not config.thresholds.get("qualification.bounded_partial_evidence", False)
            or getattr(opportunity, "opportunity_type", "") != "procurement_lot"
            or document.run_id != getattr(opportunity, "run_id", "")
            or document.doc_type is not DocType.PROCUREMENT_NOTICE or not document.publish_date
            or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or _DOCUMENT_TEMPLATE.search(document.title or "")
            or not _belongs(document, text, opportunity, config, documents, text_for)):
        return None
    role = ids.get("attachment_role") or attachment_role(document.title or "")
    if role != "tender_specification" and ids.get("trading_process") != "3C14":
        return None
    # Use a precise protocol and an interface field in the same line. A device
    # list or a protocol glossary does not establish the requirement.
    for match in re.finditer(r"[^。；;！？\n]{8,320}", text):
        quote = match[0].strip()
        if (not _INTERFACE_CONTEXT.search(quote) or not _INTERFACE.search(quote)
                or re.search(r"(?:样例|模板|示例|仅供参考|不支持|无须|无需|不要求)", quote)):
            continue
        label = "技术文件列明的接口要求"
        return ClaimProposal(
            judgment_key="INT-GENERIC", dimension=Dimension.INTEGRATION,
            fact=f"本标包{label}。原件记载 {util.norm_text(quote)}",
            quote=quote, locator=_locator(ids, *match.span(), label),
            document_id=document.document_id, source_id=document.source_id, support=Support.SUPPORT,
            applicable_unit=opportunity.execution_unit, proposed_anchor=1,
            fact_class="integration.generic", candidate_opportunity_id=opportunity.opportunity_id,
        )
    return None


def is_lot_interface_requirement_fact(proposal, document, text, opportunity, config, *, documents, text_for):
    expected = lot_interface_requirement_fact(document, text, opportunity, config,
                                              documents=documents, text_for=text_for)
    return bool(expected and util.norm_text(expected.fact) == util.norm_text(proposal.fact)
                and proposal.citations == expected.citations
                and proposal.applicable_unit == expected.applicable_unit
                and proposal.claim_scope == expected.claim_scope)


def lot_dossier_facts(document, text, opportunity, config, *, documents, text_for) -> list[ClaimProposal]:
    """Retain actual record statements separately from terms, limits, and design specifications."""
    if (opportunity.opportunity_type != "procurement_lot" or not document.publish_date
            or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not text or not _belongs(document, text, opportunity, config, documents, text_for)):
        return []
    ids = document.identifiers or {}
    role = ids.get("attachment_role") or attachment_role(document.title or "")
    contractual = (ids.get("trading_process") == "3C61" or ids.get("publisher_phase") == "RESULT_ANNOUNCEMENT"
                   or role == "contract")
    specifications = role == "tender_specification" or ids.get("trading_process") == "3C14"
    template = bool(re.search(r"模板|样例|样本|格式|填写说明", document.title or ""))
    results = {}

    def add(label, key, dimension, fact_class, match, *, quote=None):
        if label not in results:
            results[label] = ClaimProposal(
                judgment_key=key, dimension=dimension, fact=f"{label}。原件记载 {util.norm_text(quote or match[0])}",
                quote=quote or match[0], locator=_locator(ids, *match.span(), label), document_id=document.document_id,
                source_id=document.source_id, applicable_unit=opportunity.execution_unit, support=Support.BACKGROUND,
                fact_class=fact_class,
            )

    for match in _MONEY.finditer(text):
        label = match["label"]
        amount = Decimal(match["value"].replace(",", ""))
        portal_contract_field = (label == "合同金额" and ids.get("trading_process") == "3C61"
                                 and match[0].strip() in text.splitlines())
        if not (match["unit"] or match["currency"] or portal_contract_field):
            continue
        if not amount or (label in {"合同金额", "成交金额", "成交总价", "成交总金额", "中标金额"} and not contractual):
            continue
        add(f"已公开标包金额口径（{label}）", "PUR-PROJECT-FUND", Dimension.PURCHASING_POWER,
            "purchase.project_fund_general", match)
    if specifications and (funds := _FUNDS.search(text)):
        add("招标文件列明的资金来源或落实情况", "PUR-PROJECT-FUND", Dimension.PURCHASING_POWER,
            "purchase.project_fund_general", funds)
    for match in re.finditer(r"[^。；;！？\n]{8,420}", text):
        passage = match[0].strip()
        if _INTERFACE.search(passage) and (specifications or role == "contract" or "接口" in passage or "通讯" in passage):
            add("标包原件列明的设备接口要求", "INT-PARTIAL", Dimension.INTEGRATION,
                "integration.partial", match, quote=passage)
        if specifications or template or role == "contract" or _PLANNED.search(passage):
            continue
        # A certificate identifier alone in a tender is a requirement. A named
        # issued record with an actual identifier is retained as background.
        if (_DELIVERED.search(passage)
                and (role == "delivery_acceptance" or re.search(r"验收(?:公告|报告|结果)", document.title or ""))):
            add("公开交付验收结论", "WIL-TASK", Dimension.WILLINGNESS, "willingness.owned_task", match, quote=passage)
        if _CERTIFICATE.search(passage) and role == "calibration":
            add("公开计量证书编号", "COM-GENERIC", Dimension.COMPLIANCE, "compliance.generic", match, quote=passage)
        if _RUNTIME.search(passage) and role == "operating_log":
            add("公开运行记录的实际运行量", "AUT-PARTIAL", Dimension.AUTOMATION, "automation.partial", match, quote=passage)
    facts = list(results.values())
    requirement = lot_interface_requirement_fact(document, text, opportunity, config,
                                                documents=documents, text_for=text_for)
    if requirement is not None:
        facts.append(requirement)
    return facts
