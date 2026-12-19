"""Four-step claim verification and conflict detection (technical design §4.2).

Every proposed fact passes four checks before it can enter the score:

1. **原文可定位** -- document registered, text saved, quote long enough, quote
   found after whitespace normalisation, locator present; the document's
   ``access_level`` caps the highest anchor it may support
   (``thresholds.access_levels.anchor_caps``).
2. **主体/单元/任务对应** -- ``applicable_unit`` matches the opportunity's
   execution unit or the entity's unit; ``claim_scope=="group"`` is only usable
   for qualification facts (``purchase.group_revenue`` / identity), except that
   group-level *background* facts may be registered unscored; the judgement
   key's scope and the claim scope must be compatible.
3. **时间** -- The cutoff bounds publication dates and observation dates for
   verified university profiles. The latter may support the lowest direction anchor.
4. **来源与反证** -- the source family / independence key is recorded;
   ``support="rebuttal"`` is only valid for 0-anchor facts; contradicting
   support/rebuttal evidence for the same judgement key is reported by
   :func:`detect_conflicts`; unattributable scope/attribution stays a ``gap``
   claim that never enters scoring.

``willingness.procurement_event`` (``WIL-PROC-*``) claims are accepted and
returned with ``validated_anchor=None``: they only drive the opportunity's
purchase window at runtime, never the seven-dimension score.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..academic_papers import (
    COOPERATIVE_PAPER_TASK_REASON,
    INDEX_FUNDING_RECORDS,
    cited_paper_affiliation_matches,
    index_funding_line,
    index_funding_records,
    indexed_author_affiliation_matches,
    is_bound_joint_paper_digital_workflow,
    is_indexed_paper,
    paper_study_attributed,
    topic_only_abstract,
)
from .academic_originals import (
    PROFILE_SNAPSHOT,
    academic_profile_has_subject,
    academic_snapshot_available,
    academic_snapshot_day,
    faculty_site_profile_origin,
    is_university_research_funding_fact,
    is_university_sample_method_fact,
    profile_direction_observed_day,
    university_original_matches,
)
from ..config import Config
from ..domain import (
    AccessLevel,
    Claim,
    ClaimDecision,
    ClaimProposal,
    ClaimStatus,
    CitationExcerpt,
    Conflict,
    Dimension,
    DocType,
    DocumentVersion,
    Entity,
    Opportunity,
    RC,
    Support,
    ToolObservation,
    Track,
    entity_unit_matches,
    enum_value as _value,
    opportunity_unit_matches,
    parse_dimension as _dimension,
    record_attr as _attr,
)
from ..errors import VerificationError
from ..runtime.semantic_claims import (
    WORKFLOW_EQUIVALENCE_KINDS, SemanticClaimProposal, workflow_equivalence_kind,
)
from ..store import Store
from ..tools.academic_identity import author_metadata_lines
from ..tools.annual_project_rows import construction_budget_rows
from ..tools.procurement_attachments import attachment_role
from ..tools.connectors.regional_projects import NAMED_ALLOCATION, REGIONAL_TOTAL, project_mentioned
from . import independence
from .automation_scope import (
    AUTOMATION_CONTEXT_REASON, PRODUCTION_REASON, PUBLIC_TRAINING_REASON, automation_clauses,
    industrial_automation_context, laboratory_automation, manual_experiment_without_digital_records,
    public_instrument_training, training_clause,
)
from .financial_tables import (
    ISSUER_RD_EXPENSE_WEAK_REASON, annual_revenue_cells, cited_annual_issuer_rd_expense, cited_annual_revenue,
    is_issuer_rd_expense_disclosure,
)
from .automation_scope import (
    PAIN_PRODUCTION_CAPACITY,
    lab_capacity_evidence,
)
from .procurement import academic_procurement_role

#: facts that exist only as qualification evidence (never a score anchor)
QUALIFICATION_FACT_CLASSES = frozenset({"direction.identity", "purchase.group_revenue"})
#: purchase-lifecycle facts only update the opportunity window (never a score)
WINDOW_EVENT_FACT_CLASS = "willingness.procurement_event"
UNDATED_EVIDENCE = "N_UNDATED_EVIDENCE"
BODY_DATE_REASON = "N_BODY_DATE:"
PERSONAL_DIRECTION_REASON = "N_PERSONAL_DIRECTION:"
# E may request an independent review only on this explicit gap reason.
# RC.R_REVIEW_REQUIRED and RC.R_ANCHOR_UNSUPPORTED alone never authorize it.
WORKFLOW_EQUIVALENCE_REVIEWABLE = "WORKFLOW_EQUIVALENCE_REVIEWABLE"
WORKFLOW_EQUIVALENCE_SUPPORTED = "WORKFLOW_EQUIVALENCE_SUPPORTED"
AXIS_SEMANTIC_REVIEWED = "AXIS_SEMANTIC_REVIEWED"
_INTERFACE_WORDING = "已完成接口对接或联调需要原文明确记载完成情况"
#: fact classes allowed to carry ``claim_scope == "group"`` with support
GROUP_SCOPE_FACT_CLASSES = frozenset({"purchase.group_revenue", "direction.identity"})

_PROJECT_WINDOW_FACT_CLASSES = frozenset(
    {
        "direction.in_period_batch_task",
        "willingness.owned_task",
        "willingness.timeline_hint",
        "willingness.formal_active",
        "willingness.procurement_event",
        "purchase.project_fund_general",
        "purchase.unit_project_fund",
        "purchase.amount_or_owner",
        "purchase.special_purpose_amount_owner_window",
    }
)

_N_ANCHOR_CLAMPED = "N_ANCHOR_CLAMPED"

_COMPUTATIONAL_EVIDENCE = re.compile(
    r"数值模拟|计算筛选|第一性原理|密度泛函|有限元(?:分析|模拟)|分子动力学模拟|"
    r"\b(?:in silico|simulations?|computational screening|density functional theory|DFT|VASP|"
    r"finite[ -]element (?:solvers?|analys[ei]s|simulations?|model(?:s|ing|ling)?))\b",
    re.I,
)
_PAPER_THEORY_EVIDENCE = re.compile(
    _COMPUTATIONAL_EVIDENCE.pattern
    + r"|理论(?:计算|模拟|预测)|仿真|\b(?:first[- ]principles (?:calculations?|computations?)|"
    r"theoretical (?:calculations?|simulations?|predictions?)|"
    r"ab initio (?:calculations?|simulations?)|"
    r"climbing image nudged elastic band|CI-\s*NEB|computational hydrogen electrode|"
    r"generalized gradient approximation|exchange.correlation functional)\b",
    re.I,
)
_PAPER_THEORY_ONLY = re.compile(
    r"(?:不构成|不涉及|未开展|未进行)(?:本研究的|该项)?(?:实际|实物|物理)?(?:实验|试验|测量|表征)|"
    r"(?:仅有|仅为|只进行|纯)(?:理论|计算|模拟)|\b(?:purely|exclusively) theoretical\b",
    re.I,
)
_PAPER_FUNDING_FIELD = re.compile(
    r"^(?:论文索引(?:资助方|资助编号)|资助编号|基金编号|indexed (?:funder|grant number))\s*[:：]",
    re.I,
)
_PAPER_METADATA_FIELD = re.compile(
    r"^(?:标题|题名|出版日|出版者|期刊|署名|署名机构|作者|作者单位|单位|DOI|title|authors?|"
    r"affiliations?|publisher|journal)\s*[:：]|^(?:摘要|abstract)\s*[:：]?\s*$",
    re.I,
)
_PHYSICAL_EXPERIMENT = re.compile(
    r"实测|(?:进行了|完成了|采用).{0,8}实物(?:实验|测量|表征)|实际(?:制样|制备|测试|表征|测量)|"
    r"(?:实验|试验)(?:测得|观测)|(?:开展了|进行了|完成了)[^。；]{0,30}"
    r"(?:压缩|拉伸|疲劳|冲击|衍射|烧结|腐蚀|力学|抗折|材料|磨损)(?:试验|实验|测试|表征)|"
    r"(?:样品|试样|试件)(?:经|已|在实验室)[^。；]{0,30}(?:制备|成型|烧结|养护|加载|测量|表征)|"
    r"\b(?:conducted physical experiments?|laboratory measurements showed|measured experimentally|"
    r"experimentally measured|as-prepared specimens|independently prepared specimens)\b|"
    r"\b(?:uniaxial|triaxial|tensile|compression|fatigue|hardness|impact|diffraction|corrosion|"
    r"mechanical|physical|laboratory|setting[- ]time)\b[^.;]{0,34}\b(?:tests?|experiments?)\s+"
    r"(?:was|were)\s+(?:also\s+)?(?:conducted|performed|carried out)\b|"
    r"\b(?:specimens?|samples?|mixtures?|fillers?)\s+(?:was|were)\s+"
    r"(?:prepared|cast|fabricated|cured|demolded|loaded|tested|measured|characteri[sz]ed|covered with a plastic film)\b|"
    r"\b(?:compressive strength|tensile strength|bond strength|shielding performance)\s+"
    r"(?:was|were)\s+(?:tested|measured)\b",
    re.I,
)
_PAPER_PREPARATION_ACTION = r"(?:prepared|fabricated|synthesi[sz]ed|cast|deposited|grown|assembled)"
_PAPER_MEASUREMENT_ACTION = r"(?:tested|measured|characteri[sz]ed|imaged|scanned)"
_PAPER_COMPLETED_PASSIVE = r"(?:was|were|(?:has|have) been)\s+(?:\w+ly\s+){0,2}"
_REPORTED_FABRICATION = re.compile(
    rf"\b(?:{_PAPER_COMPLETED_PASSIVE}{_PAPER_PREPARATION_ACTION}|"
    rf"(?:we|the authors)\s+{_PAPER_PREPARATION_ACTION})\b|"
    rf"\b{_PAPER_COMPLETED_PASSIVE}(?!(?:simulated|model(?:l)?ed|predicted|computed|"
    r"estimated|approximated)\b)[a-z]+ed\s+(?:by|via)\s+"
    r"(?:reacting|mixing|heating|cooling|annealing|casting|pressing|grinding|depositing)\b|"
    r"(?:制备|合成|制样|沉积|生长)(?:了|完成)|(?:完成|成功)(?:了)?(?:制备|合成|制样|沉积|生长)|"
    r"(?:样品|试样|试件)[^。；]{0,20}(?:经|已)[^。；]{0,20}(?:制备|合成|成型)",
    re.I,
)
_REPORTED_MEASUREMENT = re.compile(
    rf"\b(?:{_PAPER_COMPLETED_PASSIVE}{_PAPER_MEASUREMENT_ACTION}|"
    rf"(?:we|the authors)\s+{_PAPER_MEASUREMENT_ACTION})\b|"
    r"\b(?:was|were) used to (?:image|test|measure|characteri[sz]e|scan)\b|"
    r"实验测得|实测|(?:完成|开展|进行了)(?:了)?[^。；]{0,24}(?:表征|测试|测量)|"
    r"(?:表征|测试|测量)(?:了|结果显示)",
    re.I,
)
_OTHER_STUDY_EXPERIMENT = re.compile(
    r"^\s*(?:according to|as (?:has been )?(?:reported|shown|observed|demonstrated) by)"
    r"[^.;]{0,95}(?:et al\b|(?:previous|prior|published) (?:stud(?:y|ies)|work|results?))|"
    rf"\b(?:"
    rf"in (?:an? |the )?(?:earlier|previous|prior) (?:stud(?:y|ies)|work|reports?)|"
    rf"(?:previously|earlier) {_PAPER_PREPARATION_ACTION}|"
    r"(?:literature|published) (?:data|values) (?:were|was)|"
    r"(?:stud(?:y|ies)|work|research) by [^.;]{1,50}(?:reported|found|measured))\b|"
    r"(?:已有|既有|既往|前人|他人|以往)研究(?:显示|表明|报道)|据[^。；]{0,20}(?:报道|文献)",
    re.I,
)
_NONPHYSICAL_EXPERIMENT = re.compile(
    r"\b(?:virtually|numerically|hypothetically|in principle|virtual|hypothetical)\b|"
    r"\b(?:would|could|may|might|will|should) be (?:prepared|fabricated|synthesi[sz]ed|"
    r"tested|measured|characteri[sz]ed)\b|理论上|仅用于(?:演示|模拟)|虚拟(?:生成|模型|环境)",
    re.I,
)
_PAPER_ETHICS_APPROVAL = re.compile(
    r"伦理[^。；]{0,20}(?:审批|审查|批准|批件|审批号|批准号)|"
    r"\b(?:approv(?:al|ed) (?:by|from) (?:the )?[^.;]{0,100}(?:ethics?|review committee|review board)|"
    r"animal experiments?[^.;]{0,55}(?:was|were) approved|ethics? approval)\b",
    re.I,
)
_PAPER_ROLE_ASSERTION = re.compile(
    r"(?:依托|委托|外包|交由|由)[^，。；]{0,32}(?:开展|负责|执行|完成|实施|制样|检测|测试|表征|操作|承担)|"
    r"(?<![所用基由属限源鉴])(?:在|于)(?:(?!署名)[^，。；]){1,32}"
    r"(?:开展|执行|完成|实施|制备|表征|进行(?:了)?(?:试验|实验|测试))|"
    r"(?:执行方|承担方|实施方|实际测试方|测试单位|执行单位|设备归属|设备所有方)(?:为|是|系|属于)|"
    r"设备由[^，。；]{0,25}所有|"
    r"(?:院|大学|中心|实验室|课题组|团队|本组|本单位)(?:负责|执行|完成|承担)(?:了)?"
    r"(?:实验|试验|表征|制样|测量|测试)|"
    r"(?:自行|独立|亲自|自主)(?:制备|合成|开展|执行|完成|表征|测量|测试|验证)|"
    r"\b(?:performed|conducted|carried out|executed|completed) (?:by|at)\b|"
    r"\b(?:owned|operated) by\b",
    re.I,
)
_PAPER_ROLE_EVIDENCE = re.compile(
    r"(?:由|为)[^。；]{1,46}(?:开展|执行|负责|完成|实施|制样|检测|测试|表征|操作|承担)|"
    r"(?:在|于)[^。；]{1,46}(?:开展|执行|完成|实施|制备|表征|进行(?:了)?(?:试验|实验|测试))|"
    r"(?:院|大学|中心|实验室|课题组|团队)(?:负责|执行|完成|承担)(?:了)?(?:实验|试验|表征|制样|测量|测试)|"
    r"\b(?:performed|conducted|carried out|executed|completed|operated|owned) (?:by|at) "
    r"(?!(?:all|one|the same|room temperature|ambient|the authors|us)\b)[^.;]{2,80}",
    re.I,
)
_APPROVAL_ROLE_INFERENCE = re.compile(
    r"(?:据此|由此|提示|推断|意味着|说明|表明)[^。；]{0,55}"
    r"(?:执行|开展|负责|承担|归属|自做|自测|外协)|"
    r"(?:由|在|依托)(?:该|上述)(?:院|机构|审批单位|委员会)[^。；]{0,25}"
    r"(?:执行|开展|负责|承担|完成)",
)
_PAPER_COOPERATION = re.compile(
    r"(?:合作|联合|合著|共同发表|共同署名)(?:研究|论文|实验|任务)|合著论文|合作研究|"
    r"(?:合著|共同)作者|以[^。；]{0,30}署名参与|"
    r"\b(?:collaborative (?:study|research)|coauthor(?:ed|ship)?|joint study)\b",
    re.I,
)
_PAPER_REPORTED_STUDY = re.compile(r"^同一研究")
_PAPER_BATCH_SCALE = re.compile(
    r"\b(?:[2-9]|[1-9]\d+|two|three|four|five|six|several|multiple|different|independent|"
    r"separate|replicate)(?: [a-z-]+){0,2} (?:batches|lots)\b|"
    r"\b(?:independently (?:prepared|fabricated|synthesi[sz]ed|processed)|independent) "
    r"(?:replicate |[a-z-]+ )?(?:samples|specimens|batches|runs|replicates)\b|"
    r"\b(?:high[- ]throughput |batch[- ])(?:testing|fabrication|synthesis|screening|"
    r"analysis|processing|characteri[sz]ation|measurements?)\b|"
    r"\b(?:high[- ]throughput|parallel) (?:\d+[- ]well|[a-z-]+(?: system| platform| array))\b|"
    r"(?:[2-9]|[1-9]\d+|[二三四五六七八九十两多]|多个)[个组套]?(?:独立)?(?:批次|批样品|组试样)|"
    r"(?:独立制备|独立合成|独立试验|独立批次|分批制备|分批表征|"
    r"(?:高通量|批量|并行)(?:制备|合成|筛选|测试|测量|表征|处理))",
    re.I,
)
_PAPER_BATCH_ACTIVITY = re.compile(
    r"\b(?:prepared|fabricated|synthesi[sz]ed|produced|processed|tested|screened|"
    r"measured|characteri[sz]ed|assayed|analy[sz]ed|performed|conducted|used|"
    r"selected from|collected from)\b|"
    r"采用|制备了|完成|制得|测得|实测|实际|已(?:制备|测试|表征|运行)|进行(?:了)?(?:测试|表征)",
    re.I,
)
_PLANNED_PAPER_BATCHES = re.compile(
    r"\b(?:planned|proposed|intended) to\b|"
    r"\b(?:will|would|could|should|might) (?:be )?"
    r"(?:prepare[ds]?|test(?:ed)?|fabricate[ds]?|process(?:ed)?|measure[ds]?|screen(?:ed)?)\b|"
    r"(?:拟|计划|预计|将要)(?:开展|进行|实施|制备|表征|测试)",
    re.I,
)
_PAPER_CLAUSE = re.compile(r"[。；;!?！？\n]|(?<!et al)(?<=\w)\.(?=\s)", re.I)
_PHYSICAL_EXPERIMENT_ASSERTION = re.compile(
    r"(?:含|包含|完成|开展|进行|给出|已)实测|实测(?:了|测得|得出|结果(?:显示|表明)|验证)|"
    r"(?:实际|实物)(?:制样|制备|实验|试验|测试|表征|测量)|"
    r"属于[^。；]{0,35}实验(?:[/／与及]设计|工作)|"
    r"(?:开展了|进行了|完成了)[^。；]{0,26}(?:试验|实验|实物表征)|"
    r"(?:实验|试验)(?:测得|观测到)|\b(?:measured experimentally|experimentally measured)\b",
    re.I,
)
_EXPERIMENT_DENIAL = re.compile(
    r"(?:未|没有)(?:进行|开展|实施|完成|做)(?:任何)?(?:实物|物理|实际)?(?:实验|试验|制样|测试|测量)|"
    r"仅(?:用|采用|通过)[^。；,]{0,18}(?:计算|模拟|仿真)|"
    r"\b(?:no (?:physical |laboratory )?(?:tests?|experiments?) (?:was|were) (?:performed|conducted|carried out)|"
    r"no\s+(?:(?!(?:when|while|after|before|once|as|because|although|if|that|where|which|was|were)\b)[\w-]+\s+){1,8}"
    r"(?:was|were)\s+(?:fabricated|prepared|cast|synthesi[sz]ed)|"
    r"(?:was|were)\s+(?:not|never)\s+(?:fabricated|prepared|cast|synthesi[sz]ed|tested|measured|performed)|"
    r"(?:fabricated|prepared|tested)\s+(?:by|using|via|in)\s+(?:finite[- ]element |numerical )?simulations?)\b",
    re.I,
)
_EXPERIMENT_NOT_OBSERVED = re.compile(
    r"(?:(?<!模)拟|计划|尚未|未能|未曾|将要|将于|需要|待)[^。；,]{0,18}"
    r"(?:实测|(?:实施|进行|开展|完成)[^。；,]{0,14}(?:试验|实验|表征|测量))|"
    r"虚拟(?:试样|样品|试件)|"
    r"\b(?:virtual specimens?|virtual samples?|simulated (?:uniaxial |triaxial )?(?:compression )?tests?|"
    r"no (?:physical |laboratory )?(?:tests?|experiments?)|planned (?:tests?|experiments?))\b|" + _EXPERIMENT_DENIAL.pattern,
    re.I,
)
_UNREPORTED_OBSERVATION = re.compile(
    r"(?:未|没有|无)(?:进行|开展|完成|披露|报告|提供|保留|给出)?(?:任何|可核验的)?"
    r"(?:实测|实际(?:排队|等待|耗时|周转|积压)|(?:实际|实物)(?:制样|制备|合成|实验|试验|测试|表征|测量)|实验(?:测得|观测)|"
    r"(?:排队|耗时|周转|积压|复测)(?:日志|记录|率统计))|"
    r"\b(?:not|never)\s+(?:measured experimentally|experimentally measured)\b",
    re.I,
)
_SCHEDULING_RULE = re.compile(
    r"(?:预约|送样|送检|预约测试|提交).{0,16}(?:请|应|须|必须|至少|提前)|"
    r"(?:请|应|须|必须|至少|提前).{0,20}(?:预约|送样|送检)|"
    r"\b(?:book|reserve|submit)\b.{0,55}\b(?:in advance|at least|prior to)\b",
    re.I,
)
_OBSERVED_PAIN = re.compile(
    r"(?:实测|实际|(?:记录|统计)(?:显示|表明)).{0,16}"
    r"(?:排队|等待|候机|耗时|周转|积压|延误|返测|复测|吞吐|利用率)|"
    r"(?:排队|耗时|周转|积压|复测)(?:日志|记录|率统计)|"
    r"\b(?:observed|measured|recorded)\s+(?:wait(?:ing)? time|turnaround|backlog|delay|throughput)\b",
    re.I,
)
_OPERATIONAL_WORKLOAD = re.compile(
    r"耗时|费时|人时|工时|人工负担|周转|样品积压|重复(?:人工|操作|制样)|每批(?:等待|处理|送样|耗费)|"
    r"\b(?:labor[- ]intensive|labour[- ]intensive|time[- ]consuming|operator hours?|"
    r"backlog|retests?|waiting time|turnaround time|repeated manual|"
    r"\d+ (?:samples|specimens|batches) per (?:hour|shift|day))\b",
    re.IGNORECASE,
)
_FACILITY_INVENTORY = re.compile(
    r"设备(?:清单|目录|一览)|(?:实验|测试|表征)(?:室|平台).{0,10}(?:建有|配有|配备|配置)|"
    r"\b(?:equipment inventory|instrument list|(?:lab|facility) (?:is )?equipped with)\b",
    re.IGNORECASE,
)
_PDF_PAGE_LOCATORS = (
    re.compile(r"(?:PDF\s*)?(?:第\s*)?(\d{1,6})(?:\s*[-至到]\s*(\d{1,6}))?\s*页", re.I),
    re.compile(r"(?:PDF\s*)?(?:pages?|pp?\.?)\s*(\d{1,6})(?:\s*-\s*(\d{1,6}))?", re.I),
)
_SHAREHOLDER_DISTRIBUTION = re.compile(
    r"利润分配(?:的)?(?:预案|方案)|派发现金红利|派现金红利|每(?:\s*\d+\s*)?股.{0,12}(?:分红|派息|红利)|"
    r"转增股本|送红股|\b(?:cash dividends?|dividends? per share|profit distribution plan)\b",
    re.I,
)
_PROJECT_FUNDING = re.compile(
    r"(?:项目|设备|仪器|研发|专项|采购|建设|试点).{0,12}(?:经费|预算|拨款|资金|投入|设备费|金额|限价)|"
    r"(?:项目|课题)\s*(?:喜获|获得|获)\s*(?:国家自然科学基金)?资助|"
    r"(?:经费|预算|拨款|采购限价|中标金额).{0,15}(?:元|美元|欧元|人民币)|"
    r"\b(?:project (?:budget|funding)|procurement budget|research grant|contract (?:value|amount))\b",
    re.I,
)
_ENVIRONMENTAL_RECORD = re.compile(r"环境影响(?:报告[书表]|评价文件)|环(?:审|批)[\[〔【(]20\d{2}")
_FUNDING_STATEMENT = re.compile(r"预算|经费|拨款|注资|投资|资金|购置费|拨付|拨款|支出")
_LAB_ALLOCATION = re.compile(
    r"(?:研发|实验室|中试|检测|质检|表征|分析测试).{0,18}(?:设备|仪器|经费|购置|预算|资金)"
    r"|(?:设备购置|仪器采购).{0,18}(?:研发|实验室|中试|检测|质检|表征)")
_FUNDS_COMMITTED = re.compile(r"资金(?:已落实|已到位)|已(?:拨付|下达|获批)|核定(?:经费|预算)|专项预算为")
_FINANCIAL_OR_BUSINESS_SCALE = re.compile(
    r"(?:注册资本|实缴资本|净资产|总资产|资产总额|营业收入|年营收|授信额度|融资规模|融资金额)"
    r"[^。；，]{0,26}?\d[\d,.]*\s*(?:万亿|万|亿)?\s*(?:元|美元|港元|欧元)|"
    r"(?:员工(?:总)?人数|在职员工|公司员工|生产基地数量|年产能|年产量)"
    r"[^。；，,]{0,16}?\d[\d,.]*\s*(?:万)?\s*(?:人|名|个|家|处|吨|件|片|台)|"
    r"(?:完成|获得|获批)[^。；，,]{0,16}(?:[A-Z]轮融资|战略融资|股权融资|银行授信|项目贷款)|"
    r"(?:拥有|建有|运营)[^。；，,]{0,10}\d+\s*(?:家|个|处)(?:生产基地|工厂|生产工厂)|"
    r"\b(?:registered capital|total assets|net assets|annual revenue|raised|credit facility)"
    r"\s*(?:of|was|were|:)?\s*(?:(?:US\$|\$|USD|CNY|EUR)\s*[\d,.]+|"
    r"[\d,.]+\s*(?:million|billion)?\s*(?:USD|CNY|EUR|dollars|yuan))|"
    r"\b(?:completed|secured)\s+(?:its\s+)?(?:series\s+[A-Z]|equity financing|bank financing)\b",
    re.I,
)
_GRANT_PROGRAM_RATE = re.compile(
    r"资助强度\s*(?:加倍|翻倍|统一|提高|提升|为|是|达(?:到)?|不超过|上限|最高|:\s*|(?=\d))|"
    r"(?:资助|补贴|补助)(?:最高|最高限额)?标准\s*(?:为|是|不超过|最高|上限|按|达(?:到)?|每项|单项|原则上|:\s*|(?=\d))|"
    r"(?:每项|单项)\s*(?:最高|可获|可获得)?\s*(?:资助|补贴|补助)(?:额|额度|金额)?"
    r"\s*(?:为|不超过|最高|上限|达(?:到)?|:\s*|(?=\d))",
)
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_YUAN_AMOUNT = re.compile(rf"(?<![\d.,])(?P<number>{_NUMBER})\s*(?P<scale>[万亿]?)\s*元")
_YUAN_LABEL = re.compile(
    rf"(?:合同|中标|成交)(?:金额|总价)\s*(?:\(\s*(?P<scale>[万亿]?)\s*元\s*\))?"
    rf"\s*:\s*(?:人民币|¥)?\s*(?P<number>{_NUMBER})(?![\d.,万亿])"
)
_YUAN_UNIT = re.compile(r"(?:金额单位|单位)\s*[:：]\s*(?P<scale>[万亿]?)\s*元")
_YUAN_SCALE = {"": 1, "万": 10_000, "亿": 100_000_000}
_HONOR_ONLY_CANDIDATE = re.compile(
    r"荣誉与奖励|优秀博士论文|科学技术(?:进步)?奖|技术发明奖|荣获|获奖|表彰|"
    r"获(?:得)?(?:特等|一等|二等|三等|优秀)奖|授予荣誉|"
    r"\b(?:hono[u]?rs and awards|best (?:paper|dissertation) award|"
    r"science and technology(?: progress)? award|research excellence award|"
    r"(?:won|received) (?:the |a |an )?(?:prestigious )?(?:prize|medal|honou?r|award))\b",
    re.I,
)
_AWARD_SEPARATE_PROJECT_ACTION = re.compile(
    r"(?:拟|计划|将|正在|拟于|决定|拟开展)[^。；，,]{0,25}"
    r"(?:采购|购置|建设|试点|改造|升级|扩建|扩产|上线|部署)|"
    r"(?:启动|发布|公开征集|启动了|正在实施)[^。；，,]{0,18}"
    r"(?:采购|购置|建设|试点|改造|招标|改扩建|升级)|"
    r"\b(?:planned? to|is planning to|plans to|will)\s+(?:procure|purchase|construct|retrofit|upgrade)\b",
    re.I,
)
_PAST_ADOPTION = re.compile(
    r"(?:已|曾|累计)[^。；,，]{0,12}(?:规模化应用|推广应用|应用于|输出至)|"
    r"\b(?:was|were|has been|have been) (?:widely )?(?:deployed|adopted|applied) (?:in|at|across)\b",
    re.I,
)
_COMPLETED_PLANNING_CHECK = re.compile(
    r"建设工程(?:项目)?规划核实(?:证明书|合格证|结果(?:公告|公示)?)|"
    r"竣工规划(?:核实|验收)(?:证明书|合格证|结果(?:公告|公示)?)"
)
_PROFILE_RESEARCH_FIELD = re.compile(
    r"(?:研究方向|研究领域)\s*(?:[:：;；]|为|包括)|\bresearch interests?\s*:", re.I,
)
_NAMED_RESEARCH = re.compile(
    r"(?:研究方向|研究领域|论文题目|课题名称|项目名称|获奖项目)\s*[:：]|"
    r"(?:从事|主要研究).{0,28}(?:研究|实验|测试)|"
    r"《[^》\n]*(?:材料|力学|实验|测试|表征|制备|结构|模拟|合成|晶体)[^》\n]*》|"
    r"\b(?:research interests?|research focuses? on|entitled)\b",
    re.I,
)
_ANNUAL_REPORT_DISCLOSURE = re.compile(r"年度报告|年报|\bannual report\b", re.I)
_TENDER_PRICE = re.compile(
    r"(?:投标|响应|候选人|成交|中标)(?:[人方单位总含税报价\s（）：:]{0,12})"
    r"(?:报价|价格|金额)|(?:报价|价格|金额)[^。；\n]{0,12}(?:候选人|投标人)|"
    r"中标价|成交价|合同金额|合同总价",
)
_TENDER_CEILING = re.compile(r"最高(?:投标|报价|采购)?限价|招标控制价|最高控制价|投标上限")
_TENDER_CEILING_ROW = re.compile(
    rf"(?:{_TENDER_CEILING.pattern})\s*[:：]\s*(?:人民币\s*)?\d[\d,.，]*(?:\s*[万亿])?\s*元"
)
_DEVICE_SPEC_TITLE = re.compile(r"(?:设备|仪器仪表|仪器|仪表|货物)(?:采购)?清单|技术(?:规格|参数|要求|需求)(?:书|表)?")
_DEVICE_SPEC_LABEL = re.compile(r"(?:设备|仪器|仪表|货物)(?:供应|名称|配置)\s*[:：]")
_NAMED_DEVICE = re.compile(
    r"[\u3400-\u9fffA-Za-z]{0,24}(?:测量仪|分析仪|分析器|衍射仪|显微镜|光谱仪|试验机|测试仪|"
    r"检测仪|报警器|变送器|流量计|控制器|热电偶|调节阀|分析天平|离心机|真空泵|工控机|测量系统|分析系统)"
)
_DEVICE_MODEL_OR_RANGE = re.compile(
    r"(?:规格)?型号\s*[:：]\s*(?=[A-Za-z0-9_.-]{2,32}\b)[A-Za-z0-9_.-]*\d[A-Za-z0-9_.-]*|"
    r"(?:测量范围|测量量程|量程)\s*[:：]?\s*[-−+±]?\d", re.I,
)
_EXPLICIT_BUDGET = re.compile(
    r"(?:采购预算|专项预算|设备预算|仪器预算|专项经费)[^。；\n]{0,24}\d[\d,.，]*(?:\s*万|\s*亿)?\s*元"
)
_CURRENT_EQUIPMENT = re.compile(r"(?:已安装并|目前|已正式|已投入)(?:运行|使用|使用中)|在用设备|(?:实际|正在)(?:使用|运行)|"
                                r"已(?:正式)?(?:投运|启用|接入|接入生产系统)|(?:累计|连续|实测)运行|"
                                r"\b(?:currently (?:used|operational)|in operation|has been commissioned)\b", re.I)
_EQUIPMENT_USE_FACT = re.compile(
    r"(?<!未)(?:已(?:经|正式)?(?:投入运行|投入使用|投运|启用|在用)|现已在用|正在使用|实际在用)"
    r"|\b(?:currently (?:used|operational)|has been commissioned)\b", re.I)
_PLANNED_EQUIPMENT = re.compile(
    r"设备供应\s*:|(?:拟|计划|须|应|要求)(?:[^。；\n]{0,16})(?:购置|采购|交付|安装|调试|配置|投入运行)"
    r"|(?:投标人|供应商|中标人|乙方)[^。；\n]{0,20}(?:须|应)|\b(?:shall|must)\s+(?:supply|provide|install)\b", re.I)
_INTERFACE_OR_DELIVERY = re.compile(
    r"(?<![a-z0-9])(?:HART|RS[-\s]?(?:485|232)|Modbus|OPC\s*UA|PROFINET|EtherNet/IP)(?![a-z0-9])"
    r"|4\s*[-~～–—至]\s*20\s*mA|\d+\s*(?:个\s*)?(?:日历|工作)\s*(?:天|日)", re.I)
_REALIZED_INTEGRATION = re.compile(
    r"(?<!未)(?:已(?:经)?|成功|实际|完成(?:了)?)[^，,。；;]{0,18}(?:对接|联调|接入|联通)"
    r"|(?:对接|联调|接入|联通)(?:已完成|完成|成功)"
    r"|\b(?:has been|have been|was|were)\s+(?:successfully\s+)?(?:connected|integrated)\b", re.I)
_PLANNED_INTEGRATION = re.compile(r"尚未|未能|未完成|拟|计划|待|须|应|验收前|验收后|\b(?:shall|must|planned|not yet)\b", re.I)
_LAB_USAGE_OBSERVED = re.compile(
    r"(?:现场|台账|运行日志|实际运行).{0,20}(?:中断|发生|出现|积压|延误|复测)|"
    r"\b(?:logged|recorded|experienced)\b.{0,40}\b(?:failures?|delays?|reruns?|backlog)\b", re.I,
)
_LAB_MEASURE = re.compile(r"\d+(?:\.\d+)?\s*(?:个?小时|分钟|个?工作日|天|批|件|次|%)|"
                          r"\b\d+(?:\.\d+)?\s*(?:hours?|minutes?|days?|batches|samples)\b", re.I)
_PROJECT_ACTIVITY = re.compile(
    r"(?:拟|计划|启动|实施|推进|开展|完成|投建|新增).{0,20}"
    r"(?:建设|试点|改造|采购|升级|扩建|扩产|立项|投产|上线|部署)|"
    r"(?:建设|试点|改造|采购|扩建|扩产)(?:项目|计划|工作|方案|任务)|"
    r"\b(?:construction|pilot|retrofit|procurement)\s+(?:plan|project|program)\b",
    re.I,
)


# --------------------------------------------------------------------------- #
# context
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ExperimentReview:
    """Semantic review of one exact proposal. A missing citation means the proposal was unsupported."""

    proposal: ClaimProposal
    citation: CitationExcerpt | None
    reason: str


@dataclass
class VerifyContext:
    """Everything the verifier may read; no network, no implicit clock."""

    run_id: str
    cutoff: _dt.date
    config: Config
    store: Store | None
    opportunity: Opportunity
    entity: Entity
    documents: Mapping[str, Any] = field(default_factory=dict)
    texts: Mapping[str, str] = field(default_factory=dict)
    experiment_reviews: tuple[ExperimentReview, ...] = ()
    scoring_reviews: tuple[ClaimProposal, ...] = ()
    current_observations: tuple[ToolObservation, ...] = ()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _support(value: Any) -> str:
    return str(_value(value) or "support")


def _access(doc: Any) -> str:
    return str(_value(_attr(doc, "access_level", "")) or "")


def index_only_document(doc: Any) -> bool:
    return _access(doc) in {AccessLevel.METADATA.value, AccessLevel.INDEX.value}


def scoring_source_issue(claim: Any, doc: Any, cutoff: str | _dt.date | None) -> str:
    """Check the original's reading level and date basis for scoring and publication."""

    if topic_only_abstract(doc):
        return "只提供主题文献线索，缺少评估对象归属"
    if index_only_document(doc):
        return f"读取层级为 {_access(doc)}，不能支持带原文的分数"
    anchor = _attr(claim, "validated_anchor", 0)
    level = int(anchor) if str(anchor) in {"1", "2", "3", "4", "5"} else 0
    if (_dimension(_attr(claim, "dimension", None)) is Dimension.DIRECTION
            and _support(_attr(claim, "support", None)) == Support.SUPPORT.value and level):
        additional = _attr(claim, "additional_citations", ()) or ()
        passages = (_attr(claim, "quote", ""), *(_attr(item, "quote", "") for item in additional))
        if issue := _paper_direction_issue(
            doc, passages, level=level, fact=_attr(claim, "fact", ""),
        ):
            return issue
    if (not util.parse_date(_attr(doc, "publish_date", None))
            and UNDATED_EVIDENCE not in (_attr(claim, "reasons", ()) or ())
            and not original_date_note(claim)
            and not profile_direction_observed_day(claim, doc, cutoff)):
        return "缺少公开日，无法核验时间窗"
    return ""


def _cutoff(ctx: VerifyContext) -> _dt.date:
    parsed = util.parse_date(ctx.cutoff)
    if parsed is None:
        raise VerificationError("verify context cutoff must be an ISO date")
    return parsed


def anchor_fact_classes(config: Config) -> frozenset[str]:
    """Fact classes that are referenced by at least one score anchor."""
    out: set[str] = set()
    for table in (config.rubric.anchors or {}).values():
        for spec in table.values():
            out.update(getattr(spec, "fact_classes", ()) or ())
            out.update(getattr(spec, "any_of", ()) or ())
    return frozenset(out)


def window_months_for(fact_class: str, config: Config, *, support: Any = None) -> int:
    """60 months for project/background facts, 36 months otherwise."""
    if _support(support) == Support.BACKGROUND.value:
        return int(config.thresholds.project_window_months)
    if str(fact_class or "") in _PROJECT_WINDOW_FACT_CLASSES:
        return int(config.thresholds.project_window_months)
    return int(config.thresholds.default_window_months)


_BODY_DATE = r"(\d{4}[-./年]\d{1,2}[-./月]\d{1,2}日?)"
_RELEASE_LINE = re.compile(r"(?:发布(?:日期|时间)|公开日期|发文日期)\s*[:：]\s*" + _BODY_DATE)
_EVENT_LINE = re.compile(r"(?:报告|讲座|讲坛|会议|活动)(?:日期|时间)\s*[:：]\s*" + _BODY_DATE)
_EVENT_HEADING = re.compile(r"报告|讲座|讲坛|学术预告|研讨会|论坛")


def _labelled_original_day(pattern: re.Pattern[str], text: str) -> _dt.date | None:
    days = {day for value in pattern.findall(text[:2800]) if (day := util.parse_date(value))}
    return next(iter(days)) if len(days) == 1 else None


def original_date_note(claim: Any) -> str:
    """Return the labelled original date saved by the verifier, when present."""
    return next((reason.removeprefix(BODY_DATE_REASON) for reason in _attr(claim, "reasons", ()) or ()
                 if reason.startswith(BODY_DATE_REASON)), "")


def _anchor_cap(config: Config, doc: Any) -> int:
    caps = config.thresholds.get("access_levels.anchor_caps", {}) or {}
    access = _access(doc)
    try:
        return int(caps.get(access, 5))
    except (TypeError, ValueError):
        return 5


def _pdf_quote_locator_issue(doc: Any, text: str, quote: str, locator: str) -> str:
    """Validate explicit PDF page numbers against our own extraction offsets."""
    page_ranges = (_attr(doc, "identifiers", {}) or {}).get("pdf_page_ranges")
    if (_attr(doc, "locator_kind", "") != "page" or not isinstance(page_ranges, (tuple, list))
            or not page_ranges):
        return ""
    for pattern in _PDF_PAGE_LOCATORS:
        page = pattern.fullmatch(util.norm_text(locator))
        if page is not None:
            break
    else:
        return ""
    first, last = int(page[1]), int(page[2] or page[1])
    if not 1 <= first <= last <= len(page_ranges):
        return "所引页码超出原件页数或范围无效"
    first_range, last_range = page_ranges[first - 1], page_ranges[last - 1]
    if not all(isinstance(span, (tuple, list)) and len(span) == 2
               and all(isinstance(offset, int) for offset in span) and 0 <= span[0] <= span[1]
               for span in (first_range, last_range)):
        return ""
    start, end = first_range[0], last_range[1]
    if start == end or start >= len(text):
        return "所引页码未保留可核对的正文"
    if util.find_quote(quote, text[start:end]).found:
        return ""
    if end > len(text):
        return "所引页码只保留部分正文，无法在截取范围内定位引文"
    return "引文出现在原件其他位置，所引页码内无法定位"


def citation_issue(doc: Any, text: str, citations: Sequence[CitationExcerpt], min_chars: int) -> tuple[str, str]:
    """Validate each reference against the same archived version and its own locator."""
    if not 1 <= len(citations) <= 4:
        return RC.R_REVIEW_REQUIRED, "每条事实保留一至四处直接引文，更多细节应拆为独立事实"
    seen: set[str] = set()
    for index, citation in enumerate(citations, start=1):
        quote = util.redact_pii(citation.quote)
        if len(util.norm_text(quote)) < min_chars:
            return RC.R_QUOTE_TOO_SHORT, f"第 {index} 处引文过短"
        match = util.find_quote(quote, text)
        if not match.found:
            return RC.R_QUOTE_NOT_FOUND, f"第 {index} 处引文无法在正文连续定位"
        locator = citation.locator.strip()
        if not locator:
            return RC.R_LOCATOR_MISSING, f"第 {index} 处引文缺少定位"
        if match.normalized_quote in seen:
            return RC.R_REVIEW_REQUIRED, f"第 {index} 处引文重复，需引用实际支持该细节的段落"
        seen.add(match.normalized_quote)
        if issue := _pdf_quote_locator_issue(doc, text, quote, locator):
            return RC.R_REVIEW_REQUIRED, f"第 {index} 处引文：{issue}"
    return "", ""


def requires_experiment_evidence(doc: Any, dimension: Dimension, level: int, fact: str) -> bool:
    is_paper = _value(_attr(doc, "doc_type", "")) == DocType.PAPER.value
    asserted = _UNREPORTED_OBSERVATION.sub("", fact)
    return dimension is Dimension.DIRECTION and (
        (level >= 3 and is_paper) or bool(_PHYSICAL_EXPERIMENT_ASSERTION.search(asserted))
    )


def _has_observed_experiment(quote: str) -> bool:
    for clause in _PAPER_CLAUSE.split(quote):
        if (_EXPERIMENT_NOT_OBSERVED.search(clause) or _OTHER_STUDY_EXPERIMENT.search(clause)
                or _NONPHYSICAL_EXPERIMENT.search(clause)):
            continue
        observed = _UNREPORTED_OBSERVATION.sub("", clause)
        if _PHYSICAL_EXPERIMENT.search(observed) or (
                (_REPORTED_FABRICATION.search(observed) or _REPORTED_MEASUREMENT.search(observed))
                and not _COMPUTATIONAL_EVIDENCE.search(observed)):
            return True
    return False


def _paper_metadata_excerpts(doc: Any, lines: Sequence[str]) -> bool:
    """Recognize literal excerpts of fields even when the excerpt omits the label."""
    if not lines:
        return True
    source_fields = [_attr(doc, key, "") for key in ("title", "publisher", "publish_date")]
    source_fields.append((_attr(doc, "identifiers", {}) or {}).get("doi"))
    author_rows = (_attr(doc, "raw", {}) or {}).get("authorships")
    authors = []
    if isinstance(author_rows, (list, tuple)):
        for row in author_rows:
            if not isinstance(row, Mapping) or not isinstance(row.get("name"), str):
                continue
            institutions = row.get("institutions")
            if not isinstance(institutions, (list, tuple)):
                institutions = ()
            unit_names = [unit for unit in institutions if isinstance(unit, str)]
            authors.append({"name": row["name"], "institutions": unit_names})
    source_fields.extend(author_metadata_lines(authors))
    normalized = [util.norm_for_match(value) for value in source_fields if isinstance(value, str)]
    return all(not line or any(line in value for value in normalized)
               for line in map(util.norm_for_match, lines))


def _paper_direction_issue(doc: Any, passages: Sequence[str], *, level: int, fact: str) -> str:
    """Check cited paper content independently of the proposal's score label."""
    if level < 1 or _value(_attr(doc, "doc_type", "")) != DocType.PAPER.value:
        return ""
    snippets = tuple(util.nfkc(quote) for quote in passages if quote)
    identifiers = _attr(doc, "identifiers", {}) or {}
    fields = identifiers.get(INDEX_FUNDING_RECORDS)
    records = ()
    if isinstance(fields, (list, tuple)):
        records = index_funding_records((row.get("funder"), row.get("identifier"))
                                        for row in fields if isinstance(row, Mapping))
    funding_rows = tuple(util.norm_for_match(index_funding_line(row)) for row in records)

    def funding_excerpt(line: str) -> bool:
        normalized = util.norm_for_match(line)
        return bool(_PAPER_FUNDING_FIELD.match(line)
                    or (normalized and any(normalized in row for row in funding_rows)))

    cited_funding = False
    substantive: list[str] = []
    cited_text: list[str] = []
    for snippet in snippets:
        content: list[str] = []
        for value in snippet.splitlines():
            line = value.strip()
            if funding_excerpt(line):
                cited_funding = True
            elif line and not _PAPER_METADATA_FIELD.match(line):
                content.append(line)
        if content:
            substantive.append(" ".join(content))
            cited_text.extend(content)
    if cited_funding and _paper_metadata_excerpts(doc, cited_text):
        return "论文索引资助方与编号用于追查正式资助原件，方向需另引研究内容或任务。"
    if level < 2 or any(_has_observed_experiment(quote) for quote in passages):
        return ""
    if ((_PAPER_THEORY_ONLY.search(fact) and _PAPER_THEORY_EVIDENCE.search(fact))
            or (substantive and all(_PAPER_THEORY_EVIDENCE.search(quote)
                                   or _EXPERIMENT_DENIAL.search(quote) for quote in substantive))):
        return "所引论文内容仅支持理论或计算。方向 2 档以上需引用可定位的材料方法或实际任务。"
    return ""


def _cited_experiment_action(passages: Sequence[str], action: re.Pattern[str]) -> bool:
    return any(action.search(clause) and _has_observed_experiment(clause)
               for passage in passages for clause in _PAPER_CLAUSE.split(passage))


def _reported_paper_batches(passages: Sequence[str]) -> bool:
    """Recognize completed batch work without treating statistical subsamples as batches."""
    return any(
        _PAPER_BATCH_SCALE.search(clause) and _PAPER_BATCH_ACTIVITY.search(clause)
        and not (_EXPERIMENT_NOT_OBSERVED.search(clause) or _OTHER_STUDY_EXPERIMENT.search(clause)
                 or _NONPHYSICAL_EXPERIMENT.search(clause) or _COMPUTATIONAL_EVIDENCE.search(clause)
                 or _PLANNED_PAPER_BATCHES.search(clause))
        for passage in passages for clause in _PAPER_CLAUSE.split(passage)
    )


def _cooperative_paper_task_issue(
    proposal: ClaimProposal, doc: DocumentVersion, ctx: VerifyContext, passages: Sequence[str],
) -> str:

    observations = ctx.store.list_observations(ctx.run_id, ctx.opportunity.opportunity_id) if ctx.store else ()
    if (not cited_paper_affiliation_matches(doc, proposal.citations, ctx.entity, ctx.opportunity,
                                           (*observations, *ctx.current_observations), ctx.config)):
        return "合作研究须引用同一篇论文中列明本人和对应单位的署名行。"
    if not (_cited_experiment_action(passages, _REPORTED_FABRICATION)
            and _cited_experiment_action(passages, _REPORTED_MEASUREMENT)):
        return "合作实物任务须引用本研究明确完成的制备和表征，具体分工待 Q03 另核。"
    return ""


def _experiment_grounding_issue(quote: str, review: ExperimentReview | None, *, scoring: bool) -> str:
    if review is not None:
        if review.citation is None:
            return f"语义复核未支持此档实物任务。{review.reason}"
        quote = review.citation.quote
    clauses = [clause for clause in _PAPER_CLAUSE.split(quote) if clause.strip()]
    nonphysical_only = clauses and all(_NONPHYSICAL_EXPERIMENT.search(clause) for clause in clauses)
    if (_EXPERIMENT_DENIAL.search(quote) or nonphysical_only
            or any(_OTHER_STUDY_EXPERIMENT.search(clause) for clause in clauses)):
        if not _has_observed_experiment(quote):
            return "实物任务引文明确说明未开展相关实验或相关动作只发生于模拟中"
    elif scoring and review is None and not _has_observed_experiment(quote):
        return "实物任务或实测结论需引用实际制样、试验、测量或表征的记录；署名只证明作者归属"
    return ""


_PAPER_PAIN_WORDING = "本档需要实际工序的负担或周转依据；精度、误差和分辨率等属于实验性能。"


def _anchor_grounding_issue(doc: Any, dimension: Dimension, level: int,
                            quote: str, fact: str, *, evidenced_resources: bool = False,
                            project_progress: bool = False) -> str:
    """Keep known non-supporting excerpts at the level their content establishes."""
    measured_pain = dimension is Dimension.PAIN and level >= 2
    quote = " ".join(quote.split())
    observed = _UNREPORTED_OBSERVATION.sub("", quote)
    is_paper = _value(_attr(doc, "doc_type", "")) == DocType.PAPER.value
    asserted = _UNREPORTED_OBSERVATION.sub("", fact)
    if (dimension is Dimension.PAIN and level == 1 and _FACILITY_INVENTORY.search(quote)
            and not any(pattern.search(observed) for pattern in (
                _OBSERVED_PAIN, _OPERATIONAL_WORKLOAD, _SCHEDULING_RULE, _LAB_USAGE_OBSERVED,
                _PAPER_MANUAL_LOAD,
            ))):
        return "设备清单只说明配置。痛点弱档需要工序规则或操作负担的原句。"
    if (measured_pain and is_paper and _COMPUTATIONAL_EVIDENCE.search(quote)
            and not _OBSERVED_PAIN.search(observed)):
        return "引文仅定位到计算或模拟，缺少实物实验或实测记录"
    if measured_pain and _SCHEDULING_RULE.search(quote) and not _OBSERVED_PAIN.search(observed):
        return "引文只给出预约或送样规则，缺少实际等待或积压记录"
    if (measured_pain and is_paper
            and not (_OBSERVED_PAIN.search(observed) or _OPERATIONAL_WORKLOAD.search(observed))):
        return _PAPER_PAIN_WORDING
    if dimension is Dimension.INTEGRATION and _REALIZED_INTEGRATION.search(asserted):
        if not any(_REALIZED_INTEGRATION.search(clause) and not _PLANNED_INTEGRATION.search(clause)
                   for clause in re.split(r"[。；;!?！？\n]|(?<=\w)\.(?=\s)", observed)):
            return _INTERFACE_WORDING
    if dimension is Dimension.PURCHASING_POWER and any(
            _SHAREHOLDER_DISTRIBUTION.search(value) and not _PROJECT_FUNDING.search(value)
            for value in (quote, " ".join(fact.split()))):
        return "原文或事实描述仅涉及向股东分配利润，缺少项目经费或采购预算"
    if (dimension is Dimension.PURCHASING_POWER and level == 1 and not evidenced_resources
            and not (_FINANCIAL_OR_BUSINESS_SCALE.search(quote) or _PROJECT_FUNDING.search(quote))):
        return "购买力弱信号需有可定位的财务或经营规模证据，荣誉和行业排名可作背景"
    if (dimension is Dimension.DIRECTION and level == 1 and _HONOR_ONLY_CANDIDATE.search(quote)
            and not _NAMED_RESEARCH.search(quote)):
        return "引文仅列荣誉或奖励，缺少可归属的研究方向或题名"
    if (dimension is Dimension.WILLINGNESS and level > 0
            and (_HONOR_ONLY_CANDIDATE.search(quote) or _HONOR_ONLY_CANDIDATE.search(fact))
            and not _AWARD_SEPARATE_PROJECT_ACTION.search(quote)):
        return "荣誉或奖励可作背景，意愿需要引文中明确的采购、建设、试点或改造动作"
    if (dimension is Dimension.WILLINGNESS and level > 0 and _PAST_ADOPTION.search(quote)
            and not _AWARD_SEPARATE_PROJECT_ACTION.search(quote)):
        return "成果推广或应用可作历史背景，当前采购意愿需要新的建设、改造、试点或采购动作"
    if (dimension is Dimension.WILLINGNESS and level > 0
            and _COMPLETED_PLANNING_CHECK.search(f"{_attr(doc, 'title', '')} {quote}")
            and not _AWARD_SEPARATE_PROJECT_ACTION.search(quote)):
        return "建设工程规划核实只证明既有工程及核实事项，当前意愿需要另有建设、改造、试点或采购动作"
    if (dimension is Dimension.WILLINGNESS and level == 1 and not project_progress
            and _ANNUAL_REPORT_DISCLOSURE.search(quote)
            and not _PROJECT_ACTIVITY.search(quote)):
        return "引文只说明常规披露，缺少建设、试点、改造或采购动作"
    return ""


def _official_historical_context(doc: Any, ctx: VerifyContext, quote: str, key: str) -> bool:
    if (key not in {"DIR-IDENTITY", "DIR-MENTION", "WIL-TASK", "PUR-PROJECT-FUND"}
            or _access(doc) not in {"article_text", "full_text"}):
        return False
    source = _attr(doc, "source_id", "")
    url = _attr(doc, "url", "")
    host = util.domain_of(url)
    excerpt = util.norm_for_match(f"{_attr(doc, 'title', '')} {quote}")
    entity_name = _attr(ctx.entity, "canonical_name", "")
    if key == "PUR-PROJECT-FUND":
        from ..tools.connectors.academic_portal import campus_root

        unit = _attr(ctx.entity, "primary_unit", "")
        project = _attr(ctx.opportunity, "project_ref", "")
        return bool(_attr(ctx.opportunity, "track", None) == Track.ACADEMIC and source in {"S29", "S33"}
                    and campus_root(url, ctx.config.policy) and entity_name and unit
                    and util.norm_for_match(entity_name) in util.norm_for_match(quote)
                    and util.norm_for_match(unit) in util.norm_for_match(quote)
                    and (not project or util.citations_match_project_ref((quote,), project))
                    and re.search(r"基金|科研资助", quote)
                    and re.search(r"正式批准|成功入选|批准立项|获批立项|正式获资助", quote)
                    and not re.search(r"拟获|拟入选|未获|申报中|候选名单", quote))
    if source == "S33" and _value(_attr(ctx.opportunity, "track", "")) == Track.ACADEMIC.value:
        unit = _attr(ctx.entity, "primary_unit", "")
        return bool(entity_name and unit and util.official_cn_domain_rank(url) in {1, 2}
                    and util.norm_for_match(entity_name) in excerpt and util.norm_for_match(unit) in excerpt)
    if source == "S36" and key != "DIR-IDENTITY" and _value(_attr(ctx.opportunity, "track", "")) == Track.INDUSTRY.value:
        unit = _attr(ctx.opportunity, "execution_unit", "")
        publishers = ctx.config.policy.get("first_party_publishers", ()) or ()
        return bool(unit and host in publishers and util.norm_for_match(unit) in excerpt)
    return False


_PASSAGE_DETAILS = (
    ("获奖", _HONOR_ONLY_CANDIDATE.pattern),
    ("施工图", r"施工图|construction drawings?"),
    ("建设主体责任", r"建设主体责任|建设责任主体|responsibility for (?:project )?construction"),
    ("搅拌机", r"(?:砂浆|混凝土)?搅拌机|mortar mixer|concrete mixer"),
    ("交付验收", r"交付验收|验收报告|验收合格|acceptance (?:test report|certificate)"),
    ("计量证书", r"计量(?:检定|校准)?证书|检定证书|校准证书|calibration certificate"),
    ("运行台账", r"运行台账|运行日志|operating log|operation log"),
    ("设备购置预算", r"设备购置(?:费|预算)|equipment (?:purchase |procurement )?budget"),
)
_MEASUREMENT_DETAIL = re.compile(
    r"(?<![\d.])(?P<number>\d+(?:\.\d+)?)\s*(?P<unit>μm|um|nm|mm|MPa|GPa|kW|℃|°C|%)"
    r"(?![A-Za-z])", re.I,
)
_LOCUS_IDENTIFIER = re.compile(
    r"\b(?P<front>[A-Z]{0,5}\d[\dA-Z-]{2,})\s*(?:号\s*)?(?P<kind>工作面|钻孔|测点|样品|试件)|"
    r"(?P<kind_first>工作面|钻孔|测点|样品|试件)\s*(?:编号\s*)?[:：#]?\s*(?P<tail>[A-Z]{0,5}\d[\dA-Z-]{2,})\b",
    re.I | re.ASCII,
)


def _passage_detail_issue(fact: str, passages: Sequence[str], text: str) -> str:
    """Find details borrowed from outside the excerpts, including translated facts."""
    source = util.norm_text(text)
    for label, pattern in _PASSAGE_DETAILS:
        marker = re.compile(pattern, re.I)
        if marker.search(fact) and marker.search(source) and not any(marker.search(q) for q in passages):
            return f"事实所述{label}来自其他位置，需要单独引用对应段落或删去该细节"

    def identifiers(value: str) -> set[tuple[str, str]]:
        return {((m["front"] or m["tail"]).upper(), m["kind"] or m["kind_first"])
                for m in _LOCUS_IDENTIFIER.finditer(value)}

    if identifiers(fact).difference(*(identifiers(q) for q in passages)):
        return "具体工作面、钻孔、测点、样品或试件编号需要引用原件所列编号"

    def measures(value: str) -> set[tuple[Decimal, str]]:
        return {(Decimal(match["number"]), match["unit"].casefold().replace("μ", "u").replace("°c", "℃"))
                for match in _MEASUREMENT_DETAIL.finditer(value)}

    measurements = measures(fact)
    if measurements and (measurements & measures(source)).difference(*(measures(q) for q in passages)):
        return "事实所述技术量值来自其他位置，需要单独引用含相同数值和单位的原文"
    return ""


def _yuan(match: re.Match) -> Decimal:
    return Decimal(match["number"].replace(",", "")) * _YUAN_SCALE[match["scale"] or ""]


_SPLIT_COMMA_DIGITS = re.compile(r"(,\d{1,2})\s+(?=\d{1,2}(?:,\d{3})*(?:\.\d+)?(?![\d.,]))")
_SPLIT_DEC_DIGITS = re.compile(r"(\.\d)\s+(?=\d(?![\d.,]))")
_SPLIT_DOT_DIGITS = re.compile(r"(\.)\s+(?=\d{1,2}(?![\d.,]))")
_SPLIT_BEFORE_DOT = re.compile(r"(\d)\s+(\.\d{1,2}(?![\d.,]))")


def _dewrap_pdf_numbers(text: str) -> str:
    """Rejoin currency/table numbers split mid-token across PDF line wraps."""
    fixed = text
    for _ in range(3):
        updated = _SPLIT_COMMA_DIGITS.sub(r"\1", fixed)
        updated = _SPLIT_BEFORE_DOT.sub(r"\1\2", updated)
        updated = _SPLIT_DOT_DIGITS.sub(r"\1", updated)
        updated = _SPLIT_DEC_DIGITS.sub(r"\1", updated)
        if updated == fixed:
            break
        fixed = updated
    return fixed


def _locate_raw_span(probe: str, text: str) -> int | None:
    """Return the unique raw offset of ``probe`` in ``text``, tolerating whitespace wraps."""
    pos = text.find(probe)
    if pos >= 0:
        return None if text.find(probe, pos + 1) >= 0 else pos
    compact_probe = "".join(probe.split())
    if len(compact_probe) < 6:
        return None
    offsets: list[int] = []
    compact_chars: list[str] = []
    for idx, ch in enumerate(text):
        if not ch.isspace():
            offsets.append(idx)
            compact_chars.append(ch)
    compact_text = "".join(compact_chars)
    hit = compact_text.find(compact_probe)
    if hit < 0 or compact_text.find(compact_probe, hit + 1) >= 0:
        return None
    return offsets[hit]


_EQUIPMENT_FEE = re.compile(r"(?:仪器|设备)购置(?:经)?费")
_UNCOMMITTED_FEE = re.compile(
    r"未|无|不予|尚待|拟|计划|申请中|预计|估算|取消|撤销|报价|限价|上限|建议|若|假设|"
    r"招标代理|供应商|集团合计|全校|各课题组|其他课题组|另一个|其他单位|协助|代为|转拨"
)


def _equipment_fee_issue(ctx: VerifyContext, proposal: ClaimProposal) -> str:
    """Check an awarded equipment allocation without inferring a procurement window."""
    quote = util.norm_text(proposal.quote)
    if _UNCOMMITTED_FEE.search(quote):
        return "购置费仍有条件、否定或合计口径，需同一执行方的正式核定记录。"
    if ctx.opportunity.track == Track.ACADEMIC:
        names = (ctx.entity.canonical_name, *ctx.entity.aliases) if ctx.entity else ()
    else:
        names = (ctx.opportunity.site,) if ctx.opportunity.site else (
            ctx.opportunity.execution_unit, *ctx.opportunity.unit_aliases
        )
    for part in re.split(r"[。；;！？，,\n](?!\d)", quote):
        fee = _EQUIPMENT_FEE.search(part)
        if not fee or not re.search(r"获批|批复|核定|下达|拨付|获拨|已落实|已安排", part):
            continue
        if not any(_yuan(match) > 0 for match in _YUAN_AMOUNT.finditer(part)):
            continue
        owner = part[:fee.start()]
        if not util.contains_any(owner, tuple(n for n in names if n)):
            continue
        if owner.count("课题组") > 1 or "子公司" in owner:
            continue
        if ctx.opportunity.project_ref and not util.citations_match_project_ref(
            (part,), ctx.opportunity.project_ref
        ):
            continue
        return ""
    return "购置费需在同一原句中核对执行方、核定动作和正金额。"


def _quote_detail_issue(doc: Any, dimension: Dimension, fact: str, passages: Sequence[str], text: str) -> str:
    asserted = {_yuan(match) for match in _YUAN_AMOUNT.finditer(fact)}
    if asserted:
        cited = set()
        for passage in passages:
            dewrapped = _dewrap_pdf_numbers(passage)
            cited.update(_yuan(match) for match in _YUAN_AMOUNT.finditer(dewrapped))
            cited.update(_yuan(match) for match in _YUAN_LABEL.finditer(dewrapped))
            if units := _YUAN_UNIT.search(dewrapped):
                scale = _YUAN_SCALE[units["scale"]]
                found = re.findall(rf"(?<![\d.,]){_NUMBER}(?![\d.,])", dewrapped)
                cited.update(Decimal(n.replace(",", "")) * scale for n in found)
        ids = _attr(doc, "identifiers", {}) or {}
        for row in ids.get("project_rows", ()):
            amount = str(row.get("funding") or "").replace(",", "")
            unit = row.get("funding_unit", "万元")
            if (re.fullmatch(r"\d+(?:\.\d+)?", amount)
                    and unit in {"元", "万元", "亿元"}
                    and row.get("quote") and any(util.find_quote(row["quote"], q).found for q in passages)):
                cited.add(Decimal(amount) * _YUAN_SCALE[unit.removesuffix("元")])
        if not asserted.issubset(cited) and _attr(doc, "doc_type") == DocType.ANNUAL_REPORT:
            rows = construction_budget_rows(text, ids.get("pdf_page_ranges") or (), ids.get("pdf_budget_pages") or ())
            for row in rows:
                unit = row.get("budget_unit")
                if unit in {"元", "万元", "亿元"} and any(util.find_quote(row["row_quote"], q).found for q in passages):
                    cited.add(Decimal(row["budget_amount"]) * _YUAN_SCALE[unit.removesuffix("元")])
        if not asserted.issubset(cited) and text:
            # Inherit ONLY the unambiguous table unit header (never numbers from other
            # sentences) for numbers already present inside the de-wrapped quote.
            for passage in passages:
                probe = passage.strip()
                dewrapped = _dewrap_pdf_numbers(probe)
                nums = re.findall(rf"(?<![\d.,]){_NUMBER}(?![\d.,])", dewrapped)
                if len(probe) < 6 or not nums:
                    continue
                pos = _locate_raw_span(probe, text)
                if pos is None:
                    continue
                block_start = max(
                    0,
                    text.rfind("\n\n", 0, pos) + 2 if "\n\n" in text[:pos] else 0,
                    pos - 1200,
                )
                headers = list(_YUAN_UNIT.finditer(text[block_start:pos]))
                if not headers:
                    continue
                # Require unambiguous unit header in the table block.
                if len({h["scale"] for h in headers}) == 1:
                    scale = _YUAN_SCALE[headers[-1]["scale"]]
                    cited.update(Decimal(number.replace(",", "")) * scale for number in nums)
        if not asserted.issubset(cited):
            return "事实所述金额需要在同一引文或经核对的原表行中定位"

    if dimension in (Dimension.AUTOMATION, Dimension.INTEGRATION):
        key = lambda token: re.sub(r"[\s\-~～–—至]", "", token.casefold()).replace("个", "").replace("日历日", "日历天").replace("工作日", "工作天")
        details = {key(token) for token in _INTERFACE_OR_DELIVERY.findall(fact)}
        cited_details = {key(token) for passage in passages for token in _INTERFACE_OR_DELIVERY.findall(passage)}
        if not details.issubset(cited_details):
            return "具体接口、协议和交付期限须由所引原文支持"
    return _passage_detail_issue(fact, passages, text)


def _regional_claim_issue(doc: Any, ctx: VerifyContext, dimension: Dimension, judgment_key: str,
                          fact: str, quote: str, support: str) -> str:
    evidence = (_attr(doc, "identifiers", {}) or {}).get("regional_evidence") or {}
    if dimension is Dimension.PURCHASING_POWER and REGIONAL_TOTAL.search(quote):
        if support != Support.BACKGROUND.value or not REGIONAL_TOTAL.search(fact):
            return "地方科技资金总额只作区域财政背景，平台或项目资金需单列可归属的核定金额"
    if not evidence:
        return ""
    title = _attr(doc, "title", "")
    names = tuple(evidence.get("titles") or ())
    if not evidence.get("bound") or not project_mentioned(f"{title} {quote}", names):
        return "地方项目事实须引到同一项目或共建平台，检索候选与发布单位范围均不能替代原文归属"
    if dimension is Dimension.PURCHASING_POWER and support != Support.BACKGROUND.value:
        allocations = [part for part in re.split(r"[。；;\n]", quote)
                       if NAMED_ALLOCATION.search(part) and _YUAN_AMOUNT.search(part)
                       and project_mentioned(part, names)
                       and not re.search(r"开办资金|采购限价|最高限价|成交金额|区域总投资|基金规模", part)]
        asserted = {_yuan(match) for match in _YUAN_AMOUNT.finditer(fact)}
        attributed = {_yuan(match) for part in allocations for match in _YUAN_AMOUNT.finditer(part)}
        if not allocations or not asserted.issubset(attributed):
            return "专项资金需要在同一项目的原文段落或表行列明金额和专门用途"
        if re.search(r"实际拨付|已拨[付款]|已下达", fact) and not any(
                re.search(r"已拨[付款]|已下达|下达.{0,32}资金|拨付.{0,25}[\d,.]+", part) for part in allocations):
            return "预算安排、立项和到账应分别记录，实际拨付须有具名资金下达或支出原件"
    if re.search(r"正式立项|已获立项|已批准立项", fact):
        if (not re.search(r"批准立项|决定立项|正式立项|立项通知|立项结果|立项名单|同意立项", f"{title} {quote}")
                or re.search(r"拟立项|重点储备|征求意见|申报指南", f"{title} {quote}")):
            return "重点项目名单、储备和拟立项公示各按披露阶段记录，正式立项须有立项决定"
    if judgment_key == "WIL-PROC-OPEN":
        deadline = util.parse_date(util.extract_deadline(quote))
        if not deadline or deadline < _cutoff(ctx) or re.search(r"结果|中标|成交|中选|流标|终止|废标|合同|验收", title):
            return "经核截止日期仍有效且有发布方征集原件，才能确认采购窗口开放"
    if (dimension in (Dimension.WILLINGNESS, Dimension.PURCHASING_POWER)
            and support == Support.SUPPORT.value and _value(_attr(ctx.entity, "track", "")) == Track.ACADEMIC.value
            and not project_mentioned(quote, (str(_attr(ctx.entity, "canonical_name", "") or ""),))):
        return "已发现平台层面的事实，计入个人机会需对应学者承担的任务或归属课题"
    return ""


def _mentions_project_row(text: str, row: Mapping[str, Any]) -> bool:
    title = util.norm_for_match(str(row.get("title") or "")).casefold()
    number = str(row.get("number") or "").strip()
    if title and title in util.norm_for_match(text).casefold():
        return True
    return bool(number and re.search(rf"(?<![a-z0-9]){re.escape(number)}(?![a-z0-9])", text, re.I))


def _project_row_issue(proposal: ClaimProposal, ctx: VerifyContext, doc: Any, quote: str) -> str:
    """Recognize projects by exact catalog row before attributing them to a PI."""
    if _value(_attr(ctx.entity, "track", "")) != Track.ACADEMIC.value:
        return ""
    rows = (_attr(doc, "identifiers", {}) or {}).get("project_rows") or ()
    fact = util.norm_text(_attr(proposal, "fact", "") or "")
    quoted_rows = [row for row in rows if _mentions_project_row(quote, row)]
    mentioned_rows = [row for row in rows if _mentions_project_row(fact, row)]
    if not (mentioned_rows or quoted_rows):
        return ""
    if len(quoted_rows) != 1 or any(row != quoted_rows[0] for row in mentioned_rows):
        return "引文未能唯一对应所述项目行"
    names = {util.norm_for_match(name).casefold() for name in
             (ctx.entity.canonical_name, *(ctx.entity.aliases or ())) if name}
    leaders = re.split(r"[,，、;/；\n]+", str(quoted_rows[0].get("leader") or ""))
    if not any(util.norm_for_match(leader).casefold() in names for leader in leaders):
        return "项目所属行未列研究对象为负责人"
    period = str(quoted_rows[0].get("period") or "")
    end = re.search(r"(?:至|到|—|~)\s*(20\d{2})\s*年\s*(\d{1,2})\s*月", period)
    if end and _dimension(_attr(proposal, "dimension", None)) in (Dimension.PURCHASING_POWER, Dimension.WILLINGNESS):
        cutoff = _cutoff(ctx)
        if 1 <= int(end[2]) <= 12 and (int(end[1]), int(end[2])) < (cutoff.year, cutoff.month):
            return "原件所列项目实施期已结束，可作历史项目或经费背景"
    return ""


def _shared_inventory(doc: Any) -> bool:
    return (_attr(doc, "source_id", "") == "S08"
            and (_attr(doc, "identifiers", {}) or {}).get("facility_scope") == "shared_inventory")


def _inventory_read_day(doc: Any) -> _dt.date | None:
    fetched = util.parse_datetime(_attr(doc, "fetched_at", None))
    if fetched is None or fetched.tzinfo is None:
        return None
    return fetched.astimezone(_dt.timezone(_dt.timedelta(hours=8))).date()


def shared_inventory_facts(document: DocumentVersion, text: str, entity: Entity) -> list[ClaimProposal]:
    """Record a school catalog entry with its exact wording and observation date."""
    if not _shared_inventory(document) or _access(document) not in {"full_text", "article_text"}:
        return []
    ids = document.identifiers or {}
    unit = str(ids.get("catalog_institution") or "")
    if not unit or not entity_unit_matches(entity, unit):
        return []
    rendered = str(ids.get("facility_name") or "")
    quote = f"设备名称：{rendered}"
    day = _inventory_read_day(document)
    if not day or not rendered or not util.find_quote(quote, text).found:
        return []
    fact = f"{day.isoformat()} 查阅{unit}共享目录，登记设备为{rendered}。"
    return [ClaimProposal(
        judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION,
        fact=fact, quote=quote, locator="登记字段：设备名称", document_id=document.document_id,
        source_id=document.source_id, applicable_unit=unit, support=Support.BACKGROUND,
        fact_class="automation.mention",
    )]


def _lab_subject_is_explicit(ctx: VerifyContext, doc: Any, quote: str) -> bool:
    passage = f"{_attr(doc, 'title', '')} {quote}"
    project_ref = str(_attr(ctx.opportunity, "project_ref", "") or "")
    if project_ref and util.norm_for_match(project_ref) in util.norm_for_match(passage):
        return True
    if _attr(ctx.entity, "track", None) == Track.ACADEMIC:
        names = (_attr(ctx.entity, "canonical_name", ""), *(_attr(ctx.entity, "aliases", ()) or ()),
                 _attr(ctx.entity, "group_name", ""))
        institution = util.norm_for_match(_attr(ctx.entity, "primary_unit", "") or "")
        names = tuple(name for name in names if name and util.norm_for_match(name) != institution)
    else:
        names = (_attr(ctx.opportunity, "execution_unit", ""), *(_attr(ctx.opportunity, "unit_aliases", ()) or ()))
    for name in filter(None, names):
        if util.has_cjk(name):
            if name in passage:
                return True
        elif re.search(rf"(?<!\w){re.escape(name)}(?!\w)", passage, re.I):
            return True
    return False


def _corroborated_direction_origin(ctx: VerifyContext, doc: DocumentVersion,
                                   text: str, other_unit: str) -> str:
    """Bind a personal direction across appointments without assigning experimental work."""
    from ..tools.connectors.academic_portal import campus_root, institution_mentioned
    from ..runtime.academic_seeds import grant_campus_entry_url

    entity = ctx.entity
    list_claims = getattr(ctx.store, "list_claims", None)
    campus = campus_root(doc.url, ctx.config.policy)
    if (not callable(list_claims) or not campus or not entity.primary_unit
            or doc.source_id not in {"S29", "S33"}
            or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or not academic_profile_has_subject(doc, text, entity)
            or not institution_mentioned(other_unit, text[:1200])):
        return ""
    cutoff = _cutoff(ctx)
    for claim in list_claims(ctx.opportunity.opportunity_id, ctx.run_id):
        if (claim.status != ClaimStatus.ACCEPTED or claim.support != Support.SUPPORT
                or claim.judgment_key != "DIR-IDENTITY" or claim.entity_id != entity.entity_id
                or not entity_unit_matches(entity, claim.applicable_unit)):
            continue
        origin = ctx.documents.get(claim.document_id)
        if not isinstance(origin, DocumentVersion):
            continue
        published = util.parse_date(origin.publish_date)
        source = grant_campus_entry_url(origin.url, ctx.config.policy)
        independent = campus_root(source, ctx.config.policy) if source else ""
        if (not independent or independent == campus or published is None
                or not util.in_window(published, cutoff, ctx.config.thresholds.default_window_months)):
            continue
        if any(entity.canonical_name in part.quote
               and institution_mentioned(entity.primary_unit, part.quote)
               and institution_mentioned(other_unit, part.quote)
               and re.search(r"现任|兼任|任职|教授|研究员|主任", part.quote)
               for part in claim.citations):
            return origin.document_id
    return ""


_PAPER_OPERATION = re.compile(
    r"实际(?:使用|运行|接入|部署)|(?:已|正式)(?:投入|安装|使用|运行|接入|部署|启用)|"
    r"(?:使用|采用|运行|部署|接入|启用|集成)(?:了|[^。；]{0,20}(?:系统|平台|仪器|设备|接口|软件))|"
    r"\b(?:used|operated|deployed|installed|integrated|connected|commissioned|implemented|"
    r"in (?:routine|production) use|applied experimentally)\b", re.I,
)
_PAPER_PLANNED_OPERATION = re.compile(
    r"(?:拟|计划|尚未|没有|可望|待)(?:采用|使用|投入|运行|接入|启用|部署|集成)|"
    r"\b(?:could|would|will) be (?:used|deployed|integrated|operated|implemented|controlled|regulated)|"
    r"\b(?:not|never) (?:used|deployed|integrated|operated|implemented|controlled|regulated)\b", re.I,
)
_SPECIFIC_LAB = re.compile(r"课题组|实验室|实验中心|检测中心|测试中心|共享平台|"
                          r"\b(?:laborator(?:y|ies)|lab|testing cent(?:er|re)|facility|platform)\b", re.I)


def _academic_paper_operation_bound(ctx: VerifyContext, passages: Sequence[str]) -> bool:
    """Require a cited operation in the named team, specific platform, or same project."""
    entity, opportunity = ctx.entity, ctx.opportunity
    group = _attr(entity, "group_name", "") or ""
    if util.norm_for_match(group) == util.norm_for_match(_attr(entity, "primary_unit", "") or ""):
        group = ""
    names = (_attr(entity, "canonical_name", ""), *(_attr(entity, "aliases", ()) or ()), group)
    platforms = (_attr(opportunity, "execution_unit", ""), _attr(opportunity, "site", ""),
                 _attr(opportunity, "usage_department", ""), *(_attr(opportunity, "unit_aliases", ()) or ()))
    names += tuple(platform for platform in platforms if platform and _SPECIFIC_LAB.search(platform))
    project_ref = _attr(opportunity, "project_ref", "")
    for passage in passages:
        for clause in re.split(r"[。；;!?！？\n]|(?<=\w)\.(?=\s)", passage):
            if (re.match(r"\s*(?:署名|作者单位|author(?:s| affiliations?)?)\s*[:：]", clause, re.I)
                    or not _PAPER_OPERATION.search(clause) or _PAPER_PLANNED_OPERATION.search(clause)):
                continue
            if project_ref and util.citations_match_project_ref((clause,), project_ref):
                return True
            for name in filter(None, names):
                if util.has_cjk(name) and util.norm_for_match(name) in util.norm_for_match(clause):
                    return True
                if not util.has_cjk(name) and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", clause, re.I):
                    return True
    return False


_PAPER_AUTOMATION_STEP = re.compile(
    r"程序控(?:制|温)|程序升温|自动(?:进样|配液|测量|制备|筛选|采集|控制)|流量由[^。；]{0,25}泵控制|"
    r"\b(?:temperature[- ]programm?ed|programm?ed (?:control|ramp)|"
    r"automate[ds]? (?:analysis|acquisition|sampling|measurements?|testing|"
    r"preparation|screening|dispensing)|autosampler|"
    r"(?:controlled|regulated) by (?:an? )?(?:\w+ )?(?:pump|controller))\b",
    re.IGNORECASE,
)
_PAPER_RECORDED_DATA = re.compile(
    r"采集|实测数据|记录了|\b(?:recorded|captured|acquired|measured)\b", re.IGNORECASE,
)
_PAPER_CONTROL_ACTION = re.compile(
    r"由.{0,18}泵控制|\b(?:controlled|regulated|circulated|conducted|performed)\b", re.IGNORECASE,
)
_PAPER_DIGITAL_PROCESS = re.compile(
    r"算法|脚本|数字处理|软件处理|重建|\b(?:algorithm|script|pipeline|digitized|reconstruct\w*)\b",
    re.IGNORECASE,
)
_PAPER_MANUAL_LOAD = re.compile(
    r"(?:逐(?:件|个|一|批).{0,12}(?:手工|人工)|(?:手工|人工).{0,16}(?:逐(?:件|个|一|批)|反复|费时|耗时))|"
    r"\b(?:labor[- ]intensive|labour[- ]intensive|repeated manual|"
    r"(?:each|every) (?:sample|specimen|test).{0,45}(?:manually|by hand))\b",
    re.IGNORECASE,
)
_PAPER_WEAK_WORKFLOW = re.compile(r"论文|文中|本文|该研究|本研究|合作研究|该工作")

_WORKFLOW_LAB = re.compile(
    r"实验|试验|检测|测试|样品|试样|制样|表征|"
    r"\b(?:lab(?:oratory)?|samples?|specimens?|measurements?|assays?|experiments?)\b",
    re.IGNORECASE,
)
_WORKFLOW_UNSAFE_CONTEXT = re.compile(
    r"未|不再|无需|并无|并不|没有|不需要|不必|不曾|不进行|无须|无(?:需|法|等待|积压)|"
    r"计划|拟|预计|预期|将于|将采用|将使用|将由|可用于|可以|有望|若|待启用|待部署|建议|"
    r"委托|受托|外协|代为|外包|第三方|其他团队|别组|他人|供应商|设备清单|"
    r"质量(?:管理|保证|控制)?体系|尚待|一旦|假设|如果|前提是|应当|有待|仅供演示|"
    r"产线|生产线|量产|车间|产能|产销|产量|生产(?:过程|数据|控制|记录|工序)|"
    r"\b(?:not|never|no|planned|expected|will|would|could|should|may|proposed|"
    r"outsourced|external|third.party|vendor|inventory|manufacturing|production)\b",
    re.IGNORECASE,
)
_WORKFLOW_UNIT = (
    r"万亿元|亿元|万元|千元|小时|分钟|毫秒|工作日|日历日|千克|公斤|毫克|微克|纳克|"
    r"公里|千米|厘米|毫米|微米|纳米|毫升|微升|摄氏度|百分点|"
    r"年|月|日|天|周|秒|批|次|件|台|个|元|吨|米|升|克|倍"
)
_WORKFLOW_QUANTITY = re.compile(
    r"(?<!\d)20\d{2}[-/]\d{1,2}[-/]\d{1,2}(?!\d)|"
    rf"[+−±-]?\d+(?:[.,/-]\d+)*\s*(?:[a-zμ°%]+|{_WORKFLOW_UNIT})|"
    rf"[零〇一二三四五六七八九十百千万亿两]+(?:{_WORKFLOW_UNIT})|"
    r"百分之[零〇一二三四五六七八九十百千万亿两点]+|(?P<unbound>\d+)", re.IGNORECASE,
)
_WORKFLOW_DATE = re.compile(r"(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})(?:日)?")


def _workflow_equivalence(
    ctx: VerifyContext, doc: DocumentVersion, proposal: ClaimProposal, text: str,
) -> tuple[bool, bool]:
    """Return eligibility and receipt match for the fixed-wording exceptions only."""
    if not isinstance(proposal, SemanticClaimProposal) or not workflow_equivalence_kind(
        proposal, text,
    ):
        return False, False
    quote, fact = proposal.quote, proposal.fact
    key = proposal.judgment_key
    assessment = proposal.assessment
    cutoff = _cutoff(ctx)
    event_date = util.parse_date(doc.event_date)
    if (ctx.entity is None or assessment is None
            or _access(doc) not in {"full_text", "article_text"}
            or proposal.claim_scope != "unit" or ctx.entity.identity_status == "ambiguous"
            or _WORKFLOW_UNSAFE_CONTEXT.search(quote) or _WORKFLOW_UNSAFE_CONTEXT.search(fact)
            or not _WORKFLOW_LAB.search(quote) or training_clause(quote)
            or _COMPUTATIONAL_EVIDENCE.search(quote) or _OTHER_STUDY_EXPERIMENT.search(quote)
            or _EXPERIMENT_NOT_OBSERVED.search(quote) or _NONPHYSICAL_EXPERIMENT.search(quote)
            or _PAPER_PLANNED_OPERATION.search(quote)
            or _FACILITY_INVENTORY.search(quote) or _SCHEDULING_RULE.search(quote)
            or _PLANNED_EQUIPMENT.search(quote) or _UNREPORTED_OBSERVATION.search(quote)
            or not util.parse_date(doc.publish_date)
            or event_date is not None and event_date > cutoff
            or doc.doc_type is DocType.ANNUAL_REPORT and key != "AUT-MENTION"):
        return False, False
    for year, month, day in _WORKFLOW_DATE.findall(quote):
        observed = util.parse_date(f"{year}-{int(month):02d}-{int(day):02d}")
        if observed is None or observed > cutoff:
            return False, False

    def quantities(value: str) -> tuple[str, ...] | None:
        matches = tuple(_WORKFLOW_QUANTITY.finditer(util.nfkc(value)))
        if any(match["unbound"] for match in matches):
            return None
        return tuple(util.norm_for_match(match[0]).casefold() for match in matches)

    quoted_quantities = quantities(quote)
    if quoted_quantities is None or quantities(fact) != quoted_quantities:
        return False, False
    opportunity = ctx.opportunity
    if opportunity.opportunity_type == "procurement_lot" and (
        not opportunity.lot_ref or util.norm_for_match(opportunity.lot_ref)
        not in util.norm_for_match(quote)
    ):
        return False, False
    if opportunity.project_ref and not util.citations_match_project_ref(
        (quote,), opportunity.project_ref,
    ):
        return False, False
    if doc.doc_type is DocType.PAPER and key in {"AUT-MENTION", "PAIN-RULE-ONLY"}:
        if (assessment.attribution != "attributed_study" or not _PAPER_WEAK_WORKFLOW.search(fact)
                or _PAPER_ROLE_ASSERTION.search(fact)
                or not _paper_study_linked(ctx, doc, proposal)):
            return False, False
    else:
        if opportunity.track is Track.ACADEMIC:
            names = (ctx.entity.canonical_name, *ctx.entity.aliases, ctx.entity.group_name)
            names = tuple(name for name in names if name != ctx.entity.primary_unit)
        else:
            units = (opportunity.execution_unit, *opportunity.unit_aliases)
            names = (*units, *(f"{unit}的{lab}" for unit in units if unit
                               for lab in ("实验室", "检测中心", "测试中心")))
        subject = assessment.subject
        if (assessment.attribution != "explicit" or assessment.subject_citation != 1
                or not subject or subject not in names or not quote.startswith(subject)
                or not fact.startswith(subject)):
            return False, False
    scope = (ctx.run_id, opportunity.opportunity_id, ctx.entity.entity_id)
    reviewed = any(
        isinstance(review, SemanticClaimProposal) and review == proposal
        and review.workflow_review_scope == scope for review in ctx.scoring_reviews
    )
    return True, reviewed


def _paper_workflow_signal(
    ctx: VerifyContext, doc: DocumentVersion, proposal: ClaimProposal, passages: Sequence[str],
    *, equivalent: bool = False,
) -> str:
    """Allow weak study-level workflow evidence, without assigning site or equipment ownership."""
    key = proposal.judgment_key
    if (key not in {"AUT-MENTION", "PAIN-RULE-ONLY"} or ctx.entity is None
            or proposal.support is not Support.SUPPORT
            or not _PAPER_WEAK_WORKFLOW.search(proposal.fact)
            or _PAPER_ROLE_ASSERTION.search(proposal.fact)):
        return ""
    # Semantic agreement alone cannot turn a software or instrument name into a workflow.
    actual = [
        clause for passage in passages for clause in _PAPER_CLAUSE.split(passage)
        if clause.strip() and not (
            _PAPER_PLANNED_OPERATION.search(clause) or _OTHER_STUDY_EXPERIMENT.search(clause)
            or _COMPUTATIONAL_EVIDENCE.search(clause) or _EXPERIMENT_NOT_OBSERVED.search(clause)
            or _NONPHYSICAL_EXPERIMENT.search(clause)
        )
    ]
    marker = _PAPER_AUTOMATION_STEP if key == "AUT-MENTION" else _PAPER_MANUAL_LOAD
    recorded_step = any(
        marker.search(clause) and (_PAPER_OPERATION.search(clause)
                                  or _has_observed_experiment(clause)
                                  or (key == "AUT-MENTION" and (
                                      _PAPER_RECORDED_DATA.search(clause) or _PAPER_CONTROL_ACTION.search(clause)))
                                  or (key == "PAIN-RULE-ONLY" and _PAPER_BATCH_ACTIVITY.search(clause)))
        for clause in actual
    )
    reviewed_step = False
    if proposal in ctx.scoring_reviews:
        if key == "AUT-MENTION":
            reviewed_step = (any(_PAPER_RECORDED_DATA.search(clause) for clause in actual)
                             and any(_PAPER_DIGITAL_PROCESS.search(clause) for clause in actual))
        else:
            reviewed_step = any(_OPERATIONAL_WORKLOAD.search(clause) for clause in actual)
    if not (recorded_step or reviewed_step or (equivalent and actual)):
        return ""
    if not _paper_study_linked(ctx, doc, proposal):
        return ""
    return "PAPER_STUDY_AUTOMATION_SIGNAL" if key == "AUT-MENTION" else "PAPER_STUDY_WORKLOAD_SIGNAL"


def _paper_study_linked(ctx: VerifyContext, doc: DocumentVersion, proposal: ClaimProposal) -> bool:

    if ctx.entity is None:
        return False
    observations = ctx.store.list_observations(ctx.run_id, ctx.opportunity.opportunity_id) if ctx.store else ()
    return paper_study_attributed(doc, proposal.citations, ctx.entity, ctx.opportunity,
                                  (*observations, *ctx.current_observations), ctx.config)


def _academic_procurement_scope(doc: Any, text: str, ctx: VerifyContext) -> bool:
    if _attr(ctx.opportunity, "track", None) != Track.ACADEMIC:
        return False
    identifiers = _attr(doc, "identifiers", {}) or {}
    if (identifiers.get("institution_procurement")
            or (identifiers.get("candidate_scope") == "institution_lead"
                and _attr(doc, "doc_type", None) == DocType.PROCUREMENT_NOTICE)):
        return True
    # First-pass web search can label an official correction as news.
    from ..tools.connectors.procurement import institution_procurement_anchor

    return institution_procurement_anchor(doc, text, entity=ctx.entity,
                                          opportunity=ctx.opportunity, config=ctx.config,
                                          verified_campuses=(identifiers.get("academic_work_followup") or {}).get(
                                              "campus_roots", ())) is not None


def _attachment_scope_matches(ctx: VerifyContext, doc: Any) -> bool:
    ids = _attr(doc, "identifiers", {}) or {}
    opportunity = ctx.opportunity
    if _attr(opportunity, "opportunity_type", "") != "procurement_lot":
        return False
    for field in ("project_ref", "buyer"):
        value = util.norm_for_match(str(ids.get(field) or ""))
        if not value or value != util.norm_for_match(str(_attr(opportunity, field) or "")):
            return False
    parent_id = str(ids.get("parent_notice_id") or "")
    parent = (ctx.documents or {}).get(parent_id)
    if parent is None and parent_id and ctx.store is not None:
        parent = ctx.store.find_document(parent_id)
    if (parent is None or _attr(parent, "run_id") != ctx.run_id
            or _attr(parent, "source_id") != _attr(doc, "source_id")):
        return False
    return any(entry.get("url") == _attr(doc, "url") for entry in
               (_attr(parent, "identifiers", {}) or {}).get("procurement_attachments", ())
               if isinstance(entry, Mapping))


def _attachment_locator(ids: Mapping, start: int, end: int, fallback: str) -> str:
    for page, bounds in enumerate(ids.get("pdf_page_ranges") or (), start=1):
        if (isinstance(bounds, (tuple, list)) and len(bounds) == 2
                and isinstance(bounds[0], int) and isinstance(bounds[1], int)
                and bounds[0] <= start and end <= bounds[1]):
            return f"PDF 第 {page} 页"
    return fallback


def procurement_attachment_facts(document: DocumentVersion, text: str,
                                 opportunity: Opportunity) -> list[ClaimProposal]:
    """Preserve package limits and itemized equipment from the public original."""
    ids = document.identifiers or {}
    if not ids.get("procurement_attachment") or opportunity.opportunity_type != "procurement_lot":
        return []
    common = {"document_id": document.document_id, "source_id": document.source_id,
              "applicable_unit": opportunity.execution_unit, "support": Support.BACKGROUND}
    proposals = []
    amounts = list(_TENDER_CEILING_ROW.finditer(text))
    if len(amounts) == 1:
        match = amounts[0]
        proposals.append(ClaimProposal(
            judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
            fact=f"该标包文件载明{util.norm_text(match[0])}，为公告阶段的招标上限。",
            quote=match[0], locator=_attachment_locator(ids, *match.span(), "正文中限价字段"),
            fact_class="purchase.project_fund_general", **common,
        ))

    in_specs = (ids.get("attachment_role") == "tender_specification"
                or bool(_DEVICE_SPEC_TITLE.search(document.title or "")))
    candidates = {}
    for match in re.finditer(r"[^\r\n。！？；;]+", text):
        quote = match[0].strip()
        header = re.sub(r"^[\s一二三四五六七八九十0-9.、（）()]+", "", quote)
        if _DEVICE_SPEC_TITLE.fullmatch(header.rstrip(":：")):
            in_specs = True
            continue
        if not in_specs or not 8 <= len(quote) <= 220:
            continue
        label = _DEVICE_SPEC_LABEL.search(quote)
        content = quote[label.end():] if label else quote
        specific = bool(_DEVICE_MODEL_OR_RANGE.search(content))
        named = bool(_NAMED_DEVICE.search(content))
        if not (specific or named) or not (label or "|" in quote or specific):
            continue
        key = util.norm_for_match(content)
        candidates.setdefault(key, (not specific, match.start(), match.end(), quote))
    for _, start, end, quote in sorted(candidates.values())[:2]:
        proposals.append(ClaimProposal(
            judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION,
            fact=f"标包采购文件列明设备或技术要求：{util.norm_text(quote)}。",
            quote=quote, locator=_attachment_locator(ids, start, end, "正文中设备或技术要求"),
            fact_class="automation.mention", **common,
        ))
    return proposals


def public_grant_facts(document: DocumentVersion, entity: Any, text: str) -> list[ClaimProposal]:
    """Read published award totals as background from an exact official table row."""
    program = str((document.identifiers or {}).get("funding_program") or "")
    person = str(_attr(entity, "canonical_name", "") or "")
    if (program and person and (document.identifiers or {}).get("funding_program_origin_id")
            and _attr(entity, "track", None) == Track.ACADEMIC
            and document.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)):
        for passage in re.finditer(r"[^。！？；;\n]+", text):
            pair = re.search(rf"{re.escape(person)}[^。；]{{0,40}}?(?:牵头|主持|负责)[^。；]{{0,24}}?"
                             rf"[《“\"]([^》”\"]{{4,120}})[》”\"][^。；]{{0,35}}?{re.escape(program)}[^。；]{{0,35}}?"
                             r"(?:喜获资助|获得资助|获资助|获批|获立项)", passage[0])
            if pair and not re.search(r"拟资助|拟获批|尚未|未获", passage[0]):
                return [ClaimProposal(judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
                                      fact=f"{person}牵头或负责的《{pair[1]}》获{program}项目资助。",
                                      quote=pair[0], locator=f"正文第 {text.count(chr(10), 0, passage.start()) + 1} 行",
                                      document_id=document.document_id, source_id=document.source_id,
                                      applicable_unit=entity.primary_unit, fact_class="purchase.project_fund_general")]
    if (_value(_attr(entity, "track", "")) != Track.ACADEMIC.value
            or not util.domain_of(document.url).endswith(".gov.cn")
            or not re.search(r"立项|资助结果|批准项目", document.title)
            or re.search(r"拟立项|拟资助|征求意见|申报指南", document.title)):
        return []
    names = {util.norm_for_match(name) for name in (entity.canonical_name, *entity.aliases) if name}
    institution = util.norm_for_match(entity.primary_unit or "")
    if not institution:
        return []
    proposals = []
    for row in (document.identifiers or {}).get("project_rows", ()):
        leaders = {util.norm_for_match(name) for name in re.split(r"[、，,；;/&]+", row.get("leader", ""))}
        units = {util.norm_for_match(unit) for unit in re.split(r"[、，,；;]+", row.get("institution", ""))}
        title, locator, quote = (str(row.get(key) or "") for key in ("title", "locator", "quote"))
        amount = util.norm_text(row.get("funding") or "").replace(",", "")
        unit = row.get("funding_unit", "万元")
        period = str(row.get("period") or "")
        if (not (leaders & names) or institution not in units or not title or not locator or not quote
                or not re.fullmatch(r"\d+(?:\.\d+)?", amount) or unit not in {"元", "万元", "亿元"}
                or not period or not util.find_quote(quote, text).found):
            continue
        proposals.append(ClaimProposal(
            judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
            fact=f"《{title}》公开立项财政经费为 {amount} {unit}，所列实施周期为 {period}。",
            quote=quote, locator=locator, document_id=document.document_id, source_id=document.source_id,
            applicable_unit=entity.primary_unit, support=Support.BACKGROUND,
            fact_class="purchase.project_fund_general",
        ))
        if len(proposals) >= 2:
            break
    return proposals


def verified_grant_award_fact(document: DocumentVersion, text: str, entity: Entity,
                              opportunity: Opportunity) -> ClaimProposal | None:
    """Propose committed research funding from one attributable, published project row."""
    from ..runtime.academic_seeds import funded_research_owner

    if (document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not document.publish_date
            or util.norm_for_match(entity.primary_unit or "") != util.norm_for_match(opportunity.execution_unit or "")
            or re.search(r"拟立项|拟资助|拟批准|拟支持|征求意见|申报指南|预算模板", document.title or "")):
        return None
    ids = document.identifiers or {}
    reference = ids.get("grant_followup_reference", "")
    quote = funded_research_owner(document, text, reference, entity)
    rows = [row for row in ids.get("project_rows", ())
            if str(row.get("number", "")).casefold() == reference.casefold()]
    if not quote or len(rows) != 1 or quote != rows[0].get("quote"):
        return None
    row = rows[0]
    amount = str(row.get("funding", "")).replace(",", "")
    unit = row.get("funding_unit")
    if (not re.fullmatch(r"\d+(?:\.\d+)?", amount) or Decimal(amount) <= 0
            or unit not in {"元", "万元", "亿元"} or not row.get("title") or not row.get("locator")
            or not (re.match(r"批准(?:金额|经费)|资助(?:金额|经费)", row.get("funding_header", ""))
                    or re.search(r"立项|资助结果|批准项目", document.title or ""))):
        return None
    return ClaimProposal(
        judgment_key="PUR-UNIT-FUND", dimension=Dimension.PURCHASING_POWER,
        fact=f"{entity.primary_unit}{entity.canonical_name}负责项目《{row['title']}》（{reference}），"
             f"获批科研经费 {amount} {unit}。",
        quote=quote, locator=row["locator"], document_id=document.document_id, source_id=document.source_id,
        applicable_unit=opportunity.execution_unit, fact_class="purchase.unit_project_fund",
    )


def claim_id_for(store: Any, run_id: str, opportunity_id: str) -> str:
    """Allocate the next claim id for this opportunity: ``C-<opp>-0001``."""
    if store is None:
        return util.make_id("C", run_id, opportunity_id)
    seq = store.next_seq(run_id, "claim", opportunity_id)
    return util.format_seq_id(f"C-{opportunity_id}", int(seq), 4)


def _find_document(proposal: ClaimProposal, ctx: VerifyContext) -> Any:
    doc_id = str(_attr(proposal, "document_id", "") or "")
    if not doc_id:
        return None
    documents = ctx.documents or {}
    doc = documents.get(doc_id) if isinstance(documents, Mapping) else None
    if doc is not None:
        return doc
    store = ctx.store
    if store is not None:
        try:
            return store.find_document(doc_id)
        except Exception:  # pragma: no cover - ledger unavailable
            return None
    return None


def _document_text(doc: Any, ctx: VerifyContext) -> str:
    doc_id = str(_attr(doc, "document_id", "") or "")
    texts = ctx.texts or {}
    text = texts.get(doc_id) if isinstance(texts, Mapping) else None
    if text:
        return str(text)
    store = ctx.store
    if store is not None and doc_id:
        try:
            stored = store.get_document_text(doc_id)
        except Exception:  # pragma: no cover - ledger unavailable
            stored = None
        if stored:
            return str(stored)
    return ""


# --------------------------------------------------------------------------- #
# claim construction
# --------------------------------------------------------------------------- #
def _build_claim(
    proposal: ClaimProposal,
    ctx: VerifyContext,
    *,
    dimension: Dimension,
    status: ClaimStatus,
    reason_code: str,
    reasons: Sequence[str],
    validated_anchor: int | None,
    now: str | None,
    doc: Any = None,
) -> Claim:
    opportunity = ctx.opportunity
    entity = ctx.entity
    opp_id = str(_attr(opportunity, "opportunity_id", "") or "")
    doc_id = str(_attr(proposal, "document_id", "") or "")
    return Claim(
        claim_id=claim_id_for(ctx.store, str(ctx.run_id), opp_id),
        run_id=str(ctx.run_id),
        opportunity_id=opp_id,
        entity_id=str(_attr(entity, "entity_id", "") or ""),
        judgment_key=str(_attr(proposal, "judgment_key", "") or ""),
        dimension=dimension,
        fact=util.redact_pii(str(_attr(proposal, "fact", "") or "")),
        quote=util.redact_pii(str(_attr(proposal, "quote", "") or "")),
        locator=util.redact_pii(str(_attr(proposal, "locator", "") or "")),
        additional_citations=tuple(CitationExcerpt(util.redact_pii(c.quote), util.redact_pii(c.locator))
                                   for c in proposal.additional_citations),
        document_id=doc_id,
        source_id=str(
            _attr(proposal, "source_id", "") or _attr(doc, "source_id", "") or ""
        ),
        support=Support(str(_value(_attr(proposal, "support", "support")) or "support")),
        claim_scope=str(_attr(proposal, "claim_scope", "unit") or "unit"),
        applicable_unit=str(_attr(proposal, "applicable_unit", "") or ""),
        fact_class=str(_attr(proposal, "fact_class", "") or ""),
        status=status,
        reason_code=reason_code,
        reasons=tuple(reasons),
        proposed_anchor=_attr(proposal, "proposed_anchor", None),
        validated_anchor=validated_anchor,
        device_row=_attr(proposal, "device_row", None),
        device_version=_attr(proposal, "device_version", None),
        proposer="verifier",
        evidence_independence_key=independence.source_family_key(doc) if doc is not None else "",
        created_at=now or "",
        verified_at=now or "",
    )


def _decision(
    claim: Claim | None,
    status: ClaimStatus,
    reason_code: str,
    reasons: Sequence[str],
) -> ClaimDecision:
    reasons = tuple(dict.fromkeys(str(r) for r in reasons if r))
    return ClaimDecision(
        status=status,
        reason_code=reason_code,
        reasons=reasons,
        claim=claim,
        needs_review=(status is ClaimStatus.GAP),
    )


def _reject(
    proposal: ClaimProposal,
    ctx: VerifyContext,
    dimension: Dimension,
    code: str,
    reasons: Sequence[str],
    now: str | None,
    doc: Any = None,
) -> ClaimDecision:
    all_reasons = [code, *reasons]
    claim = _build_claim(
        proposal,
        ctx,
        dimension=dimension,
        status=ClaimStatus.REJECTED,
        reason_code=code,
        reasons=[r for r in all_reasons if r],
        validated_anchor=None,
        now=now,
        doc=doc,
    )
    return _decision(claim, ClaimStatus.REJECTED, code, all_reasons)


def _review(
    proposal: ClaimProposal,
    ctx: VerifyContext,
    dimension: Dimension,
    code: str,
    reasons: Sequence[str],
    now: str | None,
    doc: Any = None,
) -> ClaimDecision:
    all_reasons = [code, *reasons]
    claim = _build_claim(
        proposal,
        ctx,
        dimension=dimension,
        status=ClaimStatus.GAP,
        reason_code=code,
        reasons=[r for r in all_reasons if r],
        validated_anchor=None,
        now=now,
        doc=doc,
    )
    return _decision(claim, ClaimStatus.GAP, code, all_reasons)


# --------------------------------------------------------------------------- #
# verification
# --------------------------------------------------------------------------- #
def verify_claim(
    proposal: ClaimProposal, ctx: VerifyContext, *, now: str | None = None
) -> ClaimDecision:
    """Run the four-step verification for one proposed claim."""
    if proposal is None:
        raise VerificationError("claim proposal is required")
    config = ctx.config
    dim = _dimension(_attr(proposal, "dimension", None))
    if dim is None:
        return _decision(None, ClaimStatus.REJECTED, RC.R_DIM_MISMATCH, (RC.R_DIM_MISMATCH,))

    # -- step 0: taxonomy -------------------------------------------------- #
    judgment_key = str(_attr(proposal, "judgment_key", "") or "")
    try:
        key = config.judgment_key(judgment_key)
    except Exception:
        key = None
    if key is None:
        return _reject(proposal, ctx, dim, RC.R_KEY_UNKNOWN, (), now)
    if str(key.dimension) != dim.value:
        return _reject(proposal, ctx, dim, RC.R_DIM_MISMATCH, (), now)

    fact_class = str(_attr(proposal, "fact_class", "") or key.fact_class or "")
    fc = config.rubric.fact_class(fact_class)
    if fc is None or fc.dimension != dim.value:
        return _reject(proposal, ctx, dim, RC.R_FACT_CLASS_MISMATCH, (), now)
    if _attr(proposal, "fact_class", "") and key.fact_class and fact_class != key.fact_class:
        return _reject(proposal, ctx, dim, RC.R_FACT_CLASS_MISMATCH, (), now)

    support = _support(_attr(proposal, "support", "support"))
    anchor_fact_classes_set = anchor_fact_classes(config)
    is_scored_fact = fact_class in anchor_fact_classes_set
    proposed_anchor = _attr(proposal, "proposed_anchor", None)
    if support == Support.REBUTTAL.value:
        if int(fc.level_hint) != 0:
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (), now)
        if proposed_anchor not in (None, 0):
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (), now)
    elif support == Support.SUPPORT.value and int(fc.level_hint) == 0 and is_scored_fact:
        return _reject(proposal, ctx, dim, RC.R_REBUTTAL_NEEDED, (), now)

    # -- step 1: original text --------------------------------------------- #
    doc = _find_document(proposal, ctx)
    if doc is None:
        return _reject(proposal, ctx, dim, RC.R_DOC_MISSING, (), now)
    if (_attr(doc, "identifiers", {}) or {}).get("candidate_scope") == "affiliation_diagnosis":
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("任职冲突原件仅用于核对身份与任职期间。",), now, doc)

    if topic_only_abstract(doc):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("主题文献仅提供需求预研线索，需另有该对象的原件。",), now, doc)
    text = _document_text(doc, ctx)
    if not text:
        return _reject(proposal, ctx, dim, RC.R_DOC_TEXT_MISSING, (), now, doc)
    min_chars = int(config.thresholds.get("report.min_quote_chars", 8))
    code, issue = citation_issue(doc, text, proposal.citations, min_chars)
    if code == RC.R_REVIEW_REQUIRED:
        return _review(proposal, ctx, dim, code, (issue,), now, doc)
    if code:
        return _reject(proposal, ctx, dim, code, (issue,), now, doc)
    cited_texts = tuple(util.redact_pii(c.quote) for c in proposal.citations)
    passages = tuple(util.norm_text(part) for part in cited_texts)
    quote_norm = "。\n".join(passages)
    fact = util.norm_text(str(_attr(proposal, "fact", "") or ""))
    if dim is Dimension.DIRECTION and support == Support.SUPPORT.value and is_scored_fact:
        cited_passages = tuple(citation.quote for citation in proposal.citations)
        if issue := _paper_direction_issue(
            doc, cited_passages, level=int(fc.level_hint), fact=fact,
        ):
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (issue,), now, doc)
    research_funding = False
    project_progress = False
    project_capital = False
    sample_method = False
    lot_requirement = False
    trial_system = False
    own_unit_claim = (_attr(proposal, "claim_scope", "unit") == "unit"
                      and util.norm_for_match(_attr(proposal, "applicable_unit", "") or "")
                      == util.norm_for_match(_attr(ctx.opportunity, "execution_unit", "") or ""))
    if (support == Support.SUPPORT.value and config.thresholds.get("qualification.bounded_weak_evidence", False)):
        if judgment_key == "PUR-WEAK":

            research_funding = is_university_research_funding_fact(proposal, doc, text, ctx.entity,
                                                                   ctx.opportunity, config)
        elif judgment_key == "WIL-NEWS" and own_unit_claim:
            from .project_trace import annual_project_progress_matches

            project_progress = annual_project_progress_matches(
                doc, text, ctx.opportunity, issuer=_attr(ctx.entity, "canonical_name", ""),
                fact=fact, citations=proposal.citations)
    if (support == Support.SUPPORT.value and config.thresholds.get("qualification.bounded_partial_evidence", False)):
        if (judgment_key == "PUR-WEAK" and own_unit_claim
                and _attr(ctx.opportunity, "track", None) == Track.INDUSTRY):
            from .project_trace import annual_project_capital_matches

            project_capital = annual_project_capital_matches(
                doc, text, ctx.opportunity, issuer=_attr(ctx.entity, "canonical_name", ""),
                fact=fact, citations=proposal.citations)
        elif judgment_key == "INT-PARTIAL":

            sample_method = is_university_sample_method_fact(proposal, doc, text, ctx.entity,
                                                              ctx.opportunity, config)
        elif judgment_key == "INT-GENERIC":
            from .lot_dossier import is_lot_interface_requirement_fact

            lot_requirement = is_lot_interface_requirement_fact(
                proposal, doc, text, ctx.opportunity, config, documents=ctx.documents.values(),
                text_for=lambda doc_id: _document_text(ctx.documents.get(doc_id), ctx))
        elif judgment_key == "AUT-PARTIAL" and _attr(ctx.opportunity, "opportunity_type", "") == "site_research":
            from .issuer_facts import is_site_automation_trial_fact

            trial_system = is_site_automation_trial_fact(proposal, doc, text, ctx.entity, ctx.opportunity, config)
    issuer = _attr(ctx.entity, "canonical_name", "")
    issuer_rd_expense = (judgment_key == "PUR-WEAK" and support == Support.SUPPORT.value
                         and cited_annual_issuer_rd_expense(proposal, doc, text, ctx.entity, ctx.opportunity, config))
    structured_revenue = (judgment_key == "PUR-GROUP-REVENUE" and support == Support.SUPPORT.value
                          and _attr(ctx.opportunity, "track", None) == Track.INDUSTRY
                          and annual_revenue_cells(doc, text, issuer))
    if structured_revenue:
        issue = ("" if cited_annual_revenue(doc, text, issuer, fact, passages)
                 else "营收须引用同一原表的主体口径、报告期、单位和对应列的营业收入")
    elif not issuer_rd_expense:
        issue = _quote_detail_issue(doc, dim, fact, passages, text)
    else:
        issue = ""
    if issue:
        return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (issue,), now, doc)
    issue = _regional_claim_issue(doc, ctx, dim, judgment_key, fact, quote_norm, support)
    if issue:
        return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (issue,), now, doc)
    cap = _anchor_cap(config, doc)
    context_only = support == Support.BACKGROUND.value and _access(doc) in {"abstract", "article_text", "full_text"}
    if int(fc.level_hint) > cap and not context_only:
        if (judgment_key == "DIR-BATCH-HINT" and support == Support.SUPPORT.value
                and _attr(ctx.opportunity, "track", None) == Track.ACADEMIC
                and isinstance(doc, DocumentVersion) and doc.doc_type is DocType.PAPER
                and doc.access_level is AccessLevel.ABSTRACT and _reported_paper_batches(passages)
                and _paper_study_linked(ctx, doc, proposal)):
            # An exact abstract can confirm the reported method, within the abstract cap.
            return verify_claim(replace(
                proposal, judgment_key="DIR-PARTIAL", fact_class="direction.partial", proposed_anchor=None,
                fact="该论文摘要报告了实际批次或成批表征。",
            ), ctx, now=now)
        return _reject(proposal, ctx, dim, RC.R_ACCESS_LEVEL_INSUFFICIENT, (), now, doc)

    # -- step 2: subject / unit / scope ------------------------------------ #
    academic_paper = (isinstance(doc, DocumentVersion) and doc.doc_type is DocType.PAPER
                      and ctx.opportunity.track is Track.ACADEMIC)
    eligible, workflow_reviewed = _workflow_equivalence(ctx, doc, proposal, text)
    equivalent = eligible and judgment_key in WORKFLOW_EQUIVALENCE_KINDS
    workflow_gap = ""
    asserted_paper_role = _PAPER_ROLE_ASSERTION.search(fact)
    paper_workflow = _paper_workflow_signal(ctx, doc, proposal, passages) if academic_paper else ""
    if academic_paper and equivalent and not paper_workflow:
        paper_workflow = _paper_workflow_signal(ctx, doc, proposal, passages, equivalent=True)
        if paper_workflow:
            workflow_gap = "论文需直接记载实物研究的实际操作步骤或负担。"
    if (academic_paper and dim is Dimension.PAIN and judgment_key == "PAIN-RULE-ONLY"
            and support == Support.SUPPORT.value and not paper_workflow):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("论文需明确记载人工或重复性工作负担。仪器清单和试验条件只用于选题。",),
                       now, doc)
    cooperative_task = (academic_paper and judgment_key == "DIR-MATERIAL-TASK"
                        and support == Support.SUPPORT.value
                        and (_PAPER_COOPERATION.search(fact)
                             or (_PAPER_REPORTED_STUDY.search(fact) and not asserted_paper_role)))
    approval_passages = academic_paper and any(_PAPER_ETHICS_APPROVAL.search(quote) for quote in passages)
    if (approval_passages or cooperative_task) and asserted_paper_role:
        has_role_evidence = any(_PAPER_ROLE_EVIDENCE.search(clause)
                                and not _PAPER_ETHICS_APPROVAL.search(clause)
                                and not _EXPERIMENT_NOT_OBSERVED.search(clause)
                                for passage in passages for clause in _PAPER_CLAUSE.split(passage))
        if not has_role_evidence or (approval_passages and _APPROVAL_ROLE_INFERENCE.search(fact)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("审批和署名仅支持对应关系，实际执行方、场地或设备归属需另引直接记录。",),
                           now, doc)
    if cooperative_task:
        if issue := _cooperative_paper_task_issue(proposal, doc, ctx, passages):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED, (issue,), now, doc)
    approval_background = (approval_passages and judgment_key == "DIR-PARTIAL"
                           and support == Support.SUPPORT.value and _PAPER_ETHICS_APPROVAL.search(fact)
                           and not any(_has_observed_experiment(quote) for quote in passages))
    if approval_background:
        proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
        support = Support.BACKGROUND.value
    if (judgment_key == "DIR-IDENTITY" and _attr(ctx.opportunity, "track", None) == Track.ACADEMIC
            and isinstance(doc, DocumentVersion) and is_indexed_paper(doc)):
        observations = ctx.store.list_observations(ctx.run_id, ctx.opportunity.opportunity_id) if ctx.store else ()
        if not indexed_author_affiliation_matches(doc, proposal.citations, ctx.entity, ctx.opportunity,
                                                  (*observations, *ctx.current_observations), config):
            return _reject(proposal, ctx, dim, RC.R_UNIT_MISMATCH,
                           ("姓名相同的书目仅作线索，需在同一作者署名行核对所属单位。",), now, doc)
    if (_attr(ctx.opportunity, "track", None) == Track.ACADEMIC and _attr(doc, "doc_type", None) == DocType.PAPER
            and dim == Dimension.PURCHASING_POWER and is_scored_fact and support == Support.SUPPORT.value):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("论文资助信息用于追查正式立项或经费原件；购买力需核实课题归属及经费或采购用途。",), now, doc)
    joint_paper_workflow = False
    if (_attr(ctx.opportunity, "track", None) == Track.ACADEMIC and _attr(doc, "doc_type", None) == DocType.PAPER
            and dim in (Dimension.AUTOMATION, Dimension.INTEGRATION) and is_scored_fact
            and support != Support.BACKGROUND.value and not paper_workflow
            and not _academic_paper_operation_bound(ctx, passages)):
        # Safe downgrade: when a model over-claims AUT-PARTIAL (level 2) on an attributed
        # paper whose passage actually satisfies the level-1 paper workflow signal, downgrade
        # to AUT-MENTION (level 1) instead of discarding a valid weak automation signal.
        if judgment_key == "AUT-PARTIAL" and support == Support.SUPPORT.value:
            downgraded = replace(proposal, judgment_key="AUT-MENTION", proposed_anchor=1)
            downgraded_signal = _paper_workflow_signal(ctx, doc, downgraded, passages)
            if downgraded_signal:
                proposal = downgraded
                judgment_key = "AUT-MENTION"
                spec = config.rubric.judgment("AUT-MENTION")
                fact_class = spec.fact_class if spec else "automation.mention"
                paper_workflow = downgraded_signal
        if (not paper_workflow and judgment_key == "AUT-MENTION" and support == Support.SUPPORT.value
                and own_unit_claim and _access(doc) in {"full_text", "article_text"}
                and config.thresholds.get("qualification.bounded_joint_paper_digital_workflow", False)):

            joint_paper_workflow = is_bound_joint_paper_digital_workflow(
                proposal, doc, text, ctx.entity, ctx.opportunity, config,
                observations=ctx.store.list_observations(ctx.run_id, ctx.opportunity.opportunity_id) if ctx.store else ())
        if not paper_workflow and not joint_paper_workflow:
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("论文署名和方法描述可作背景，自动化或集成评分须引用本人、课题组或本机会平台的实际使用或对接记录。",),
                           now, doc)
    academic_procurement = _academic_procurement_scope(doc, text, ctx)
    if (academic_procurement and (is_scored_fact or fact_class == WINDOW_EVENT_FACT_CLASS)
            and support != Support.BACKGROUND.value
            and not academic_procurement_role(ctx.entity, quote_norm)):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("校级采购需在原文中明确本人或课题组的实际使用、实施或负责关系。",), now, doc)
    # 单位级线索（采购公告、共享仪器页等）可以进候选池，但只到执行单位，
    # 不能单独支撑"本人痛点"结论——否则等于把单位的问题算到个人头上。
    if (dim is Dimension.PAIN and support == Support.SUPPORT.value
            and str((_attr(doc, "identifiers", {}) or {}).get("candidate_scope") or "")
            == "institution_lead"):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("单位级线索：原件未指向本人，不得单独支撑个人痛点，需人工复核。",
                        ), now, doc)
    unit = str(_attr(proposal, "applicable_unit", "") or "").strip()
    scope = str(_attr(proposal, "claim_scope", "unit") or "unit")
    if scope == "unknown":
        return _review(
            proposal, ctx, dim, RC.R_REVIEW_REQUIRED, (RC.R_SCOPE_UNCLEAR,), now, doc
        )
    if not unit:
        return _reject(proposal, ctx, dim, RC.R_UNIT_MISMATCH, (), now, doc)
    entity = ctx.entity
    if (judgment_key == "DIR-IDENTITY" and _value(_attr(ctx.opportunity, "track", "")) == Track.ACADEMIC.value
            and _attr(doc, "source_id", "") == "S29" and support == Support.SUPPORT.value):
        excerpt = util.norm_for_match(f"{_attr(doc, 'title', '')} {quote_norm}").casefold()
        names = (_attr(entity, "canonical_name", ""), *(_attr(entity, "aliases", ()) or ()))
        if not any(name and util.norm_for_match(name).casefold() in excerpt for name in names):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("学术身份需在官网原件题名或引文中对应到本人。",), now, doc)
    site_opportunity = _attr(ctx.opportunity, "opportunity_type", "") == "site_research"
    traced_site = False
    if _attr(doc, "source_id", "") == "S41":
        from ..tools.connectors.project_trace import project_in

        traced = (_attr(doc, "identifiers", {}) or {}).get("project_trace") or {}
        if not traced.get("bound") or (not (project_progress or project_capital) and not project_in(quote_norm, traced)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("引文需要直接对应已验证的同一项目",), now, doc)
        traced_site = (traced.get("kind") == "site" and traced.get("subject") == ctx.opportunity.execution_unit
                       and traced.get("origin_document_id") == ctx.opportunity.origin_document_id)
    if site_opportunity and is_scored_fact and support in (Support.SUPPORT.value, Support.REBUTTAL.value):
        site_names = {util.norm_for_match(name) for name in (
            _attr(ctx.opportunity, "execution_unit", ""), *(_attr(ctx.opportunity, "unit_aliases", ()) or ())
        ) if name}
        unit_key = util.norm_for_match(unit)
        excerpt = util.norm_for_match(f"{_attr(doc, 'title', '')} {quote_norm}")
        if unit_key not in site_names or (
                _attr(doc, "document_id", "") != _attr(ctx.opportunity, "origin_document_id", None)
                and not traced_site and not any(name in excerpt for name in site_names)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("引文需归属此机会的执行基地",), now, doc)
    unit_ok = opportunity_unit_matches(ctx.opportunity, unit) or (
        entity is not None and entity_unit_matches(entity, unit)
    ) or unit in (_attr(ctx.opportunity, "unit_aliases", ()) or ())
    personal_direction_origin = ""
    if (not unit_ok and judgment_key == "DIR-MENTION" and support == Support.SUPPORT.value
            and ctx.opportunity.track == Track.ACADEMIC and isinstance(doc, DocumentVersion)
            and isinstance(entity, Entity) and entity.identity_status != "ambiguous"):
        personal_direction_origin = _corroborated_direction_origin(ctx, doc, text, unit)
    if not unit_ok and not personal_direction_origin:
        return _reject(proposal, ctx, dim, RC.R_UNIT_MISMATCH, (), now, doc)
    if scope == "group" and support != Support.BACKGROUND.value:
        if fact_class not in GROUP_SCOPE_FACT_CLASSES:
            return _reject(proposal, ctx, dim, RC.R_GROUP_SCOPE_NOT_ALLOWED, (), now, doc)
    allowed_scopes = {
        "unit": {"unit"},
        "group": {"group"},
        "institution": {"institution", "unit"},
    }.get(str(key.scope or "unit"), {"unit", "institution", "group"})
    if scope == "group" and support == Support.BACKGROUND.value:
        # 集团口径背景事实：作用域首先是集团披露，可登记但不计分。
        allowed_scopes = allowed_scopes | {"group"}
    if scope not in allowed_scopes:
        return _reject(proposal, ctx, dim, RC.R_SCOPE_UNCLEAR, (), now, doc)
    candidate_opp = str(_attr(proposal, "candidate_opportunity_id", "") or "")
    if candidate_opp and candidate_opp != str(_attr(ctx.opportunity, "opportunity_id", "") or ""):
        return _review(
            proposal, ctx, dim, RC.R_REVIEW_REQUIRED, ("CANDIDATE_OPPORTUNITY_MISMATCH",), now, doc
        )

    identifiers = _attr(doc, "identifiers", {}) or {}
    work_kind = (identifiers.get("academic_work_followup") or {}).get("kind")
    if ((identifiers.get("grant_followup_reference") or work_kind in
         {"official_project", "project_procurement", "procurement_original"}) and is_scored_fact
            and support != Support.BACKGROUND.value and dim in (Dimension.WILLINGNESS, Dimension.PURCHASING_POWER)
            and not _lab_subject_is_explicit(ctx, doc, quote_norm)):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("项目标识用于追溯项目，引文仍须明确本人或课题组的项目归属。",), now, doc)
    if (work_kind == "field_trial" and is_scored_fact and support != Support.BACKGROUND.value
            and not _lab_subject_is_explicit(ctx, doc, quote_norm)):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("同现场的试验资料需明确本人或课题组的实际参与，再支撑个人维度。",), now, doc)
    shared_inventory = _shared_inventory(doc)
    attachment = bool(identifiers.get("procurement_attachment") or identifiers.get("parent_notice_id"))
    lab_operation = (_attr(doc, "source_id", "") == "S40"
                     and _attr(doc, "doc_type", None) == DocType.FACILITY_NOTICE)
    if shared_inventory:
        catalog_unit = str(identifiers.get("catalog_institution") or "")
        if (judgment_key != "AUT-MENTION" or support != Support.BACKGROUND.value
                or not catalog_unit or not entity_unit_matches(entity, catalog_unit)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("共享目录只证实学校登记了设备，可登记为背景。",), now, doc)
    if attachment:
        if not _attachment_scope_matches(ctx, doc):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("采购附件需绑定同一公告、采购人和标包编号。",), now, doc)
        if fact_class == WINDOW_EVENT_FACT_CLASS or (
                dim is Dimension.WILLINGNESS and support != Support.BACKGROUND.value):
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                           ("采购状态需由发布方公告证明。",), now, doc)
    if (lab_operation and support != Support.BACKGROUND.value
            and not _lab_subject_is_explicit(ctx, doc, quote_norm)):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("机构层面的运行说明可作背景，需定位所述对象或课题。",), now, doc)

    # -- step 3: dates / window -------------------------------------------- #
    experiment_candidate = support == Support.SUPPORT.value and requires_experiment_evidence(
        doc, dim, int(fc.level_hint), fact)
    experiment_review = None
    if experiment_candidate:
        # Match the original proposal before an undated profile can be recorded as background.
        experiment_review = next((review for review in ctx.experiment_reviews if review.proposal == proposal
                                  and (review.citation is None or review.citation in proposal.citations)), None)
    publish = util.parse_date(_attr(doc, "publish_date", None))
    body_release = _labelled_original_day(_RELEASE_LINE, text) if publish is None else None
    publish = publish or body_release
    cutoff = _cutoff(ctx)
    allow_undated = publish is None and bool(
        config.thresholds.get("time_windows.allow_undated_evidence", False)
    )
    profile_snapshot = False
    profile_direction = False
    profile_origin = None
    months = window_months_for(fact_class, config, support=support)
    event_day = None
    if (dim is Dimension.DIRECTION and _attr(ctx.opportunity, "track", None) == Track.ACADEMIC
            and _attr(doc, "doc_type", None) in {DocType.NEWS, DocType.OTHER}
            and _EVENT_HEADING.search(_attr(doc, "title", "") or "")):
        event_day = _labelled_original_day(_EVENT_LINE, text)
    historical_event = (event_day is not None and event_day < util.window_start(cutoff, months))
    outside_window = historical_event or bool(publish and not util.in_window(publish, cutoff, months))
    if (publish is None and isinstance(doc, DocumentVersion) and isinstance(entity, Entity)
            and isinstance(ctx.opportunity, Opportunity) and ctx.opportunity.track is Track.ACADEMIC
            and entity.identity_status != "ambiguous"
            and doc.doc_type in {DocType.NEWS, DocType.OTHER, DocType.FACILITY_NOTICE}
            and support in {Support.SUPPORT.value, Support.BACKGROUND.value}):
        excerpt = util.norm_for_match(quote_norm).casefold()
        named_profile = academic_profile_has_subject(doc, text, entity)
        profile_original = bool(personal_direction_origin) or (
            university_original_matches(doc, text, entity, config)
            and (named_profile
                 or any(util.norm_for_match(name).casefold() in excerpt
                        for name in (entity.canonical_name, *entity.aliases) if name and util.norm_for_match(name)))
        )
        if (allow_undated and not profile_original
                and academic_profile_has_subject(doc, text, entity, verified_group_site=True)):
            profile_origin = faculty_site_profile_origin(
                doc, entity, config, cutoff=cutoff, documents=ctx.documents, texts=ctx.texts,
            )
            if profile_origin is not None:
                named_profile = profile_original = True
        profile_snapshot = profile_original and academic_snapshot_available(doc, cutoff)
        if allow_undated and profile_original and not profile_snapshot:
            return _reject(proposal, ctx, dim, RC.R_DATE_AFTER_CUTOFF,
                           ("原件快照查阅日晚于评估截止日。",), now, doc)
        if (allow_undated and not profile_snapshot and doc.source_id in {"S29", "S33"}
                and doc.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT} and not shared_inventory):
            from ..tools.connectors.academic_portal import campus_root, institution_mentioned

            if not (entity.primary_unit and campus_root(doc.url, config.policy)
                    and _lab_subject_is_explicit(ctx, doc, quote_norm)
                    and institution_mentioned(entity.primary_unit, quote_norm)):
                return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                               ("引文需明确对应本人或项目，以及所属机构。",), now, doc)
        profile_direction = (profile_snapshot and named_profile and judgment_key == "DIR-MENTION"
                             and support == Support.SUPPORT.value and int(fc.level_hint) == 1
                             and (allow_undated or academic_snapshot_day(doc, cutoff) is not None)
                             and (personal_direction_origin or proposal in ctx.scoring_reviews
                                  or any(_PROFILE_RESEARCH_FIELD.search(part) for part in passages)))
        if profile_snapshot and judgment_key != "DIR-IDENTITY" and not profile_direction:
            support = Support.BACKGROUND.value
            proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
    if publish is None:
        inventory_day = _inventory_read_day(doc) if shared_inventory else None
        if allow_undated and inventory_day and inventory_day > cutoff:
            return _reject(proposal, ctx, dim, RC.R_DATE_AFTER_CUTOFF,
                           ("目录查阅日晚于评估截止日。",), now, doc)
        inventory_snapshot = inventory_day == cutoff and _access(doc) in {"full_text", "article_text"}
        if not (profile_snapshot or inventory_snapshot or allow_undated):
            return _reject(proposal, ctx, dim, RC.R_DATE_MISSING, (), now, doc)
    elif publish > cutoff:
        return _reject(proposal, ctx, dim, RC.R_DATE_AFTER_CUTOFF, (), now, doc)
    historical_background = (outside_window and (support == Support.BACKGROUND.value
                             or (judgment_key == "PUR-PROJECT-FUND" and support == Support.SUPPORT.value))
                             and _official_historical_context(doc, ctx, quote_norm, judgment_key))
    if historical_event and support != Support.REBUTTAL.value and _lab_subject_is_explicit(ctx, doc, quote_norm):
        historical_background = True
    if historical_background and support == Support.SUPPORT.value:
        support = Support.BACKGROUND.value
        proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
    if outside_window and not historical_background:
        return _reject(proposal, ctx, dim, RC.R_DATE_OUT_OF_WINDOW, (), now, doc)

    if experiment_candidate:
        issue = _experiment_grounding_issue(quote_norm, experiment_review, scoring=support == Support.SUPPORT.value)
        if issue:
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (issue,), now, doc)

    paper_batch_background = (academic_paper and judgment_key == "DIR-BATCH-HINT"
                              and support == Support.SUPPORT.value
                              and not _reported_paper_batches(passages))
    if paper_batch_background:
        proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
        support = Support.BACKGROUND.value

    if dim is Dimension.PAIN and is_scored_fact and support != Support.BACKGROUND.value:
        lab_quote = lab_capacity_evidence(text, cited_texts, fact, level=int(fc.level_hint))
        if lab_quote == "":
            return _review(
                proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                (PAIN_PRODUCTION_CAPACITY,
                 "生产、产销和产线利用率不能证明实验负担或余量，需另引实验运行记录。"),
                now, doc,
            )
        if lab_quote is not None:
            quote_norm = lab_quote

    if lab_operation and is_scored_fact and support != Support.BACKGROUND.value and dim is Dimension.PAIN:
        observed = _UNREPORTED_OBSERVATION.sub("", quote_norm)
        has_observation = _OBSERVED_PAIN.search(observed) or _LAB_USAGE_OBSERVED.search(observed)
        weak_workload = (ctx.opportunity.track is Track.ACADEMIC and judgment_key == "PAIN-RULE-ONLY"
                         and _PAPER_MANUAL_LOAD.search(observed) and _PAPER_BATCH_ACTIVITY.search(observed)
                         and not _SCHEDULING_RULE.search(quote_norm) and not _PAPER_PLANNED_OPERATION.search(quote_norm))
        if not (has_observation or weak_workload) and equivalent:
            workflow_gap = "实验室痛点需要同一工序的实际运行观察。"
        elif (not (has_observation or weak_workload)
              or (int(fc.level_hint) >= 4 and not _LAB_MEASURE.search(observed))):
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                           ("实验室痛点需要实际运行观察，量化判断需实际观测值。",), now, doc)

    if (dim is Dimension.AUTOMATION and support == Support.REBUTTAL.value
            and not any(manual_experiment_without_digital_records(p) for p in passages)):
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       ("自动化反证须同时证明同一实验流程全程手工且无电子记录。",), now, doc)

    environmental_context_only = False
    if support == Support.SUPPORT.value:
        level = int(fc.level_hint)
        doc_type = _attr(doc, "doc_type", None)
        if is_scored_fact and level > 0 and dim in (Dimension.AUTOMATION, Dimension.INTEGRATION):
            procurement = attachment or academic_procurement or doc_type == DocType.PROCUREMENT_NOTICE
            role = identifiers.get("attachment_role") or (attachment_role(_attr(doc, "title", "")) if procurement else "")
            spec = (role in {"tender_specification", "evaluation", "contract"}
                    or identifiers.get("trading_process") in {"3C14", "3C31", "3C51", "3C52", "3C61"}
                    or (procurement and _PLANNED_EQUIPMENT.search(quote_norm)))
            if spec and not lot_requirement:
                return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                               ("招标、评标和合同的拟供规格只作背景，现场能力须由对应的运行或对接原件证明。",), now, doc)
        if dim is Dimension.AUTOMATION and is_scored_fact and level > 0:
            if ctx.opportunity.track is Track.ACADEMIC:
                training_source = public_instrument_training(
                    f"{_attr(doc, 'title', '')}\n{quote_norm}"
                )
                operations = tuple(
                    clause for passage in passages for clause in automation_clauses(passage)
                    if not training_clause(clause) and laboratory_automation(clause)
                )
                if training_source and not _academic_paper_operation_bound(ctx, operations):
                    return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                                   (AUTOMATION_CONTEXT_REASON, PUBLIC_TRAINING_REASON), now, doc)
            elif ctx.opportunity.track is Track.INDUSTRY and not any(
                laboratory_automation(passage) for passage in passages
            ):
                context_reason = next(
                    filter(None, map(industrial_automation_context, passages)), "",
                )
                if equivalent and context_reason != PRODUCTION_REASON:
                    workflow_gap = "原句需描述实验设备、样品流程或实验记录中的自动操作。"
                elif context_reason or judgment_key == "AUT-MENTION":
                    reason = context_reason or (
                        "自动化弱档需定位实验设备、样品流程或实验记录中的自动操作。"
                        "工艺和产能描述只能作背景。"
                    )
                    return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                                   (AUTOMATION_CONTEXT_REASON, reason), now, doc)
            if (ctx.opportunity.track is Track.INDUSTRY and level > 1
                    and doc_type is DocType.ANNUAL_REPORT and ctx.entity is not None
                    and own_unit_claim):
                from .issuer_facts import issuer_automation_mention_proposal

                weak = issuer_automation_mention_proposal(doc, text, ctx.entity, ctx.opportunity)
                if weak:
                    activation = util.norm_for_match(weak.quote).rstrip("。.!！？")
                    operations = {
                        util.norm_for_match(passage).rstrip("。.!！？") for passage in passages
                        if laboratory_automation(passage)
                    }
                    if operations == {activation}:
                        return verify_claim(weak, ctx, now=now)
        if dim is Dimension.AUTOMATION and (level >= 3 or _EQUIPMENT_USE_FACT.search(fact)):
            current_use = _CURRENT_EQUIPMENT.search(quote_norm)
            if _PLANNED_EQUIPMENT.search(quote_norm) or (not current_use and not equivalent):
                return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                               ("目前在用需要同一设备的使用或运行记录。",), now, doc)
            if not current_use:
                workflow_gap = "目前在用需要同一设备的使用或运行记录。"
        if (dim is Dimension.PURCHASING_POWER and level > 0 and _GRANT_PROGRAM_RATE.search(quote_norm)):
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                           ("资助计划统一标准只作背景，项目经费或专项预算需引用项目对应的核定金额。",), now, doc)
        if (attachment and dim is Dimension.PURCHASING_POWER and level > 0
                and (_value(_attr(ctx.opportunity, "window_status", "")) not in {"open_solicitation", "intent"}
                     or identifiers.get("attachment_role") not in {"tender_specification", "publication"}
                     or not _EXPLICIT_BUDGET.search(quote_norm)
                     or _TENDER_CEILING.search(f"{quote_norm} {fact}")
                     or _TENDER_PRICE.search(f"{quote_norm} {fact}"))):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("限价、报价和合同金额只作标包背景，当前专项预算需由开放采购原件单独列明。",), now, doc)
        if (judgment_key == "PUR-SPECIAL" and not _EXPLICIT_BUDGET.search(quote_norm)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("专项购买力需在引文中列出具体设备或采购用途对应的专项金额。",), now, doc)
        event_date = util.parse_date(_attr(doc, "event_date", None))
        if (dim is Dimension.WILLINGNESS and is_scored_fact and event_date is not None
                and event_date < util.window_start(cutoff, months)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("原件所述动作已超出意愿观察时间窗",), now, doc)
        track = _attr(ctx.opportunity, "track", None)
        project_ref = str(_attr(ctx.opportunity, "project_ref", "") or "")
        declaration = config.sources.get(str(_attr(doc, "source_id", "") or ""))
        if (not site_opportunity and track == Track.INDUSTRY and not project_ref and is_scored_fact
                and declaration is not None and declaration.connector == "company_site_directory"):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("企业基地原件应在对应执行基地下核验",), now, doc)
        if (track == Track.INDUSTRY and dim is Dimension.PURCHASING_POWER and level > 0
                and (_ENVIRONMENTAL_RECORD.search(util.norm_for_match(f"{_attr(doc, 'title', '')} {text[:2200]}"))
                     or identifiers.get("environmental_parent_document_id"))):
            if not _FUNDING_STATEMENT.search(fact) or not _FUNDING_STATEMENT.search(quote_norm):
                return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                               ("排放限值及其他环评指标不构成预算或经费证据。",), now, doc)
            from ..decision.workflow import scoped_environmental_lab_funding

            environmental_context_only = not (scoped_environmental_lab_funding(ctx.opportunity, proposal)
                and any(_LAB_ALLOCATION.search(part) and _FUNDS_COMMITTED.search(part) and _YUAN_AMOUNT.search(part)
                        for part in re.split(r"[。；;\n]", quote_norm)))
        if (doc_type == DocType.NEWS and judgment_key == "PUR-PROJECT-FUND"
                and _EQUIPMENT_FEE.search(quote_norm)):
            issue = _equipment_fee_issue(ctx, proposal)
            if issue:
                return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED, (issue,), now, doc)
        elif (doc_type == DocType.NEWS
                and fact_class in {"purchase.project_fund_general", "purchase.unit_project_fund"}
                and not _PROJECT_FUNDING.search(quote_norm)):
            if (eligible and judgment_key == "PUR-PROJECT-FUND"
                    and re.search(r"获拨|核拨|拨付|划拨|获批|下达", quote_norm)
                    and re.search(r"项目|课题|研发|仪器|设备", quote_norm)
                    and re.search(r"(?<![\d.])[1-9]\d*(?:\.\d+)?(?:万|亿)?元", quote_norm)
                    and not re.search(r"申请|申报|报价|限价|成交|合同|营收|分红|补偿", quote_norm)):
                workflow_gap = "核对已拨付的项目款项、用途和执行单位。"
            else:
                return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                               ("原件引文需说明对应经费、预算或资金投入",), now, doc)
        if (site_opportunity and doc_type == DocType.NEWS and dim is Dimension.PAIN
                and int(fc.level_hint) >= 2 and not _OBSERVED_PAIN.search(quote_norm)
                and not re.search(r"瓶颈|滞后|等待|排队|积压|复测|返测|耗时|故障|难以满足", quote_norm)):
            if equivalent:
                workflow_gap = "原句需直接证明对应实验工序已发生的痛点。"
            else:
                return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                               ("产量、降本或环保成果需另有原文证明对应工序的痛点",), now, doc)
        if (dim in (Dimension.DIRECTION, Dimension.WILLINGNESS, Dimension.PURCHASING_POWER)
                and is_scored_fact and int(fc.level_hint) > 0
                and fact_class != WINDOW_EVENT_FACT_CLASS
                and doc_type == DocType.PROCUREMENT_NOTICE and track == Track.INDUSTRY and not attachment):
            normalized_refs = {util.norm_for_match(ref).casefold()
                               for ref in util.procurement_project_refs(text)}
            if not project_ref or normalized_refs != {util.norm_for_match(project_ref).casefold()}:
                return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                               ("采购公告所述动作或预算需绑定机会与公告一致的项目编号",), now, doc)
        if (dim is Dimension.PURCHASING_POWER and int(fc.level_hint) > 0
                and (academic_procurement or doc_type == DocType.PROCUREMENT_NOTICE)
                and (_TENDER_PRICE.search(f"{quote_norm} {fact}")
                     or _TENDER_CEILING.search(f"{quote_norm} {fact}"))):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("投标报价、候选报价或已成交金额只作采购历史，需原公告核实预算",), now, doc)
        group_report = (
            doc_type == DocType.ANNUAL_REPORT and track == Track.INDUSTRY
                and entity is not None and not project_ref
                and util.norm_for_match(unit) in {
                    util.norm_for_match(str(_attr(entity, name, "") or ""))
                    for name in ("canonical_name", "group_name")})
        annual_expenditure = (doc_type == DocType.ANNUAL_REPORT and track is Track.INDUSTRY
                              and any(is_issuer_rd_expense_disclosure(p) for p in passages))
        if ((group_report or annual_expenditure
                or (site_opportunity and doc_type == DocType.ANNUAL_REPORT and not project_ref))
                and dim is Dimension.PURCHASING_POWER and int(fc.level_hint) > 0
                and not (project_capital or issuer_rd_expense)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("集团年报中的预算需绑定具体工程或执行单位",), now, doc)
        if group_report and dim is Dimension.WILLINGNESS and is_scored_fact and not project_progress:
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("集团年报中的项目动作需绑定具体工程或执行单位",), now, doc)
        issue = _project_row_issue(proposal, ctx, doc, quote_norm)
        if issue:
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED, (issue,), now, doc)
        issue = _anchor_grounding_issue(doc, dim, int(fc.level_hint), quote_norm, fact,
                                        evidenced_resources=research_funding or project_capital or issuer_rd_expense,
                                        project_progress=project_progress)
        if issue == _PAPER_PAIN_WORDING and equivalent:
            workflow_gap = issue
        elif (issue == _INTERFACE_WORDING and eligible
              and judgment_key in {"INT-PARTIAL", "INT-CUSTOMER-EVIDENCE"}
              and re.search(r"已|成功|实际", quote_norm)
              and re.search(r"回传|写入|同步|推送|接收", quote_norm)
              and re.search(r"接口|系统|数据库|LIMS|API", quote_norm, re.I)
              and not _PLANNED_INTEGRATION.search(quote_norm)):
            workflow_gap = issue
        elif issue:
            return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED, (issue,), now, doc)
        if judgment_key == "WIL-PROC-AWARDED":
            markers = ("中标候选人公示", "成交候选人公示", "拟中标", "评标结果公示")
            title = str(_attr(doc, "title", "") or "")
            if any(marker in title for marker in markers) or (
                    any(marker in quote_norm for marker in markers)
                    and not any(result in title for result in ("中标结果", "成交结果", "中标公告", "成交公告"))):
                return _reject(proposal, ctx, dim, RC.R_ANCHOR_UNSUPPORTED,
                               ("候选人公示尚不能证明已中标",), now, doc)

    # -- step 3b: device-table gate for integration 4/5 -------------------- #
    if dim is Dimension.INTEGRATION and int(fc.level_hint) >= 4:
        from ..decision import device as device_mod

        gate = device_mod.check_level(
            int(fc.level_hint),
            config,
            device_version=str(_attr(proposal, "device_version", "") or ""),
            model=_attr(proposal, "device_row", None),
            joint_validation=(fact_class == "integration.joint_validation"),
            strict=True,
        )
        if not gate.ok:
            extra = tuple(f"device:{name}" for name in gate.missing)
            return _reject(proposal, ctx, dim, gate.reason_code, extra, now, doc)

    # -- accept ------------------------------------------------------------- #
    from ..decision.workflow import (
        INDUSTRY_CONSTRUCTION_FACTS, academic_construction_background, industry_construction_scope, workflow_enabled,
    )

    construction_background = (
        support == Support.SUPPORT.value and _attr(ctx.opportunity, "track", None) == Track.INDUSTRY
        and fact_class in INDUSTRY_CONSTRUCTION_FACTS and workflow_enabled(config, Track.INDUSTRY)
        and industry_construction_scope(ctx.opportunity, doc, proposal, cutoff) is None
    )
    academic_intent_background = (
        support == Support.SUPPORT.value and _attr(ctx.opportunity, "track", None) == Track.ACADEMIC
        and fact_class in INDUSTRY_CONSTRUCTION_FACTS and workflow_enabled(config, Track.ACADEMIC)
        and academic_construction_background(doc, text, proposal, ctx.entity)
    )
    aggregate_funding_background = (
        support == Support.SUPPORT.value and _attr(ctx.opportunity, "track", None) == Track.ACADEMIC
        and fact_class in {"purchase.unit_project_fund", "purchase.amount_or_owner", "purchase.special_purpose_amount_owner_window"}
        and re.search(r"(?:我院|全院|学院|我校|全校|学校)[^。；\n]{0,40}(?:\d+\s*项(?:课题|项目)?|共获|合计|累计|总经费)", quote_norm)
        and re.search(r"共计|共获|合计|累计|总经费", quote_norm)
    )
    undated_time_bound = allow_undated and fact_class in {
        "direction.in_period_batch_task", "purchase.special_purpose_amount_owner_window",
        "purchase.rebuttal_no_fund",
        "willingness.formal_active", "willingness.rebuttal_cancelled", WINDOW_EVENT_FACT_CLASS,
    }
    if construction_background or academic_intent_background or aggregate_funding_background or undated_time_bound:
        proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
        support = Support.BACKGROUND.value
    if environmental_context_only:
        proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
        support = Support.BACKGROUND.value
    index_background = is_scored_fact and index_only_document(doc) and support != Support.BACKGROUND.value
    if index_background:
        proposal = replace(proposal, support=Support.BACKGROUND, proposed_anchor=None)
        support = Support.BACKGROUND.value
    if workflow_gap and not workflow_reviewed and support == Support.SUPPORT.value:
        return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                       (WORKFLOW_EQUIVALENCE_REVIEWABLE, workflow_gap), now, doc)
    axis_reviewed = False
    if (is_scored_fact and support == Support.SUPPORT.value
            and isinstance(proposal, SemanticClaimProposal) and proposal.assessment
            and proposal.assessment.scoring_axis == dim):
        if (re.search(r"尚未|未曾|并未|从未|未获|未能|暂停|撤销|已取消", quote_norm)
                and not re.search(r"尚未|未曾|并未|从未|未获|未能|暂停|撤销|已取消", fact)):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("AXIS_SEMANTIC_CONFLICT", "改写丢失了原文的否定或中止条件。"), now, doc)
        bound = (ctx.run_id, ctx.opportunity.opportunity_id, ctx.opportunity.entity_id)
        axis_reviewed = any(
            isinstance(review, SemanticClaimProposal) and review == proposal
            and review.axis_review_scope == bound for review in ctx.scoring_reviews
        )
        if not axis_reviewed and util.norm_for_match(fact) != util.norm_for_match(proposal.quote):
            return _review(proposal, ctx, dim, RC.R_REVIEW_REQUIRED,
                           ("AXIS_SEMANTIC_PENDING",), now, doc)
    if support == Support.BACKGROUND.value:
        validated_anchor: int | None = None
    elif support == Support.REBUTTAL.value:
        validated_anchor = 0
    elif is_scored_fact and (not profile_snapshot or profile_direction):
        validated_anchor = int(fc.level_hint)
    else:
        validated_anchor = None
    reasons: list[str] = []
    if workflow_gap and workflow_reviewed and support == Support.SUPPORT.value:
        reasons.append(WORKFLOW_EQUIVALENCE_SUPPORTED)
    if axis_reviewed:
        reasons.append(AXIS_SEMANTIC_REVIEWED)
    if experiment_review is not None and support == Support.SUPPORT.value:
        reasons.append("EXPERIMENT_SEMANTIC_SUPPORTED")
    if proposed_anchor is not None and int(proposed_anchor) != validated_anchor:
        reasons.append(_N_ANCHOR_CLAMPED)
    if fact_class == WINDOW_EVENT_FACT_CLASS:
        reasons.append("WINDOW_EVENT_ONLY")
    if scope == "group" and support == Support.BACKGROUND.value:
        reasons.append("GROUP_BACKGROUND_UNSCORED")
    if historical_background:
        reasons.append("HISTORICAL_BACKGROUND")
    if event_day is not None:
        reasons.append(f"{BODY_DATE_REASON}活动日 {event_day.isoformat()}")
    elif body_release is not None:
        reasons.append(f"{BODY_DATE_REASON}文内公开日 {body_release.isoformat()}")
    if allow_undated:
        reasons.append(UNDATED_EVIDENCE)
    if personal_direction_origin:
        reasons.append(f"{PERSONAL_DIRECTION_REASON}{personal_direction_origin}")
    if profile_snapshot:

        reasons.append(PROFILE_SNAPSHOT)
        if profile_origin is not None:
            reasons.append(f"FACULTY_SITE_ORIGIN:{profile_origin.document_id}")
    if index_background:
        reasons.append("INDEX_CONTEXT_ONLY")
    if construction_background:
        reasons.append("INDUSTRY_CONSTRUCTION_CONTEXT_ONLY")
    if academic_intent_background:
        reasons.append("ACADEMIC_CONSTRUCTION_CONTEXT_ONLY")
    if aggregate_funding_background:
        reasons.append("ACADEMIC_AGGREGATE_FUNDING_CONTEXT_ONLY")
    if environmental_context_only:
        reasons.append("ENVIRONMENTAL_INVESTMENT_CONTEXT_ONLY")
    if research_funding or project_progress:
        reasons.append("BOUNDED_WEAK_EVIDENCE")
    if issuer_rd_expense:
        reasons.append(ISSUER_RD_EXPENSE_WEAK_REASON)
    if project_capital or sample_method or lot_requirement or trial_system:
        reasons.append("BOUNDED_PARTIAL_EVIDENCE")
    if joint_paper_workflow:
        reasons.append("JOINT_PAPER_DIGITAL_WORKFLOW_WEAK")
    if paper_workflow:
        reasons.append(paper_workflow)
        if proposal not in ctx.scoring_reviews or (
                judgment_key == "AUT-MENTION" and not _PAPER_AUTOMATION_STEP.search(fact)
                and not _PAPER_DIGITAL_PROCESS.search(fact)):
            fact = ("该论文报告了实际采用的程序控制或自动处理步骤。"
                    if judgment_key == "AUT-MENTION"
                    else "该论文明确报告了该实物实验环节的操作负担。")
            proposal = replace(proposal, fact=fact)
    if cooperative_task and support == Support.SUPPORT.value:
        reasons.append(COOPERATIVE_PAPER_TASK_REASON)
    if approval_background:
        reasons.append("PAPER_APPROVAL_CONTEXT_ONLY")
    if paper_batch_background:
        reasons.append("PAPER_BATCH_CONTEXT_ONLY")
    claim = _build_claim(
        proposal,
        ctx,
        dimension=dim,
        status=ClaimStatus.ACCEPTED,
        reason_code=RC.OK_ACCEPTED,
        reasons=reasons,
        validated_anchor=validated_anchor,
        now=now,
        doc=doc,
    )
    return _decision(claim, ClaimStatus.ACCEPTED, RC.OK_ACCEPTED, reasons)


def verify_batch(
    proposals: Iterable[ClaimProposal], ctx: VerifyContext, *, now: str | None = None
) -> list[ClaimDecision]:
    """Verify a batch of proposals in input order (deterministic)."""
    return [verify_claim(proposal, ctx, now=now) for proposal in proposals or ()]


# --------------------------------------------------------------------------- #
# conflicts
# --------------------------------------------------------------------------- #
def detect_conflicts(
    opportunity_id: str,
    claims: Sequence[Claim],
    documents: Mapping[str, Any],
    *,
    run_id: str,
    now: str | None = None,
) -> list[Conflict]:
    """Report support/rebuttal contradictions about the *same* unit and period.

    A conflict requires the same judgment key **and** the same applicable unit;
    two different bases of one group may legitimately report opposite states.
    Claims whose publication dates are more than ``conflicts.max_months_apart``
    apart (default 24) are treated as facts about different periods, not as a
    contradiction; a missing date keeps the conservative conflict behaviour.
    """
    def unit_key(claim: Any) -> str:
        return util.norm_for_match(str(_attr(claim, "applicable_unit", "") or ""))

    def claim_date(claim: Any):
        document = documents.get(str(_attr(claim, "document_id", "") or ""))
        return util.parse_date(_attr(document, "publish_date", None)) if document else None

    max_months = 24
    groups: dict[tuple[str, str], list[Claim]] = {}
    for claim in claims or ():
        if str(_value(_attr(claim, "status", "")) or "") != ClaimStatus.ACCEPTED.value:
            continue
        key = str(_attr(claim, "judgment_key", "") or "")
        if not key:
            continue
        groups.setdefault((key, unit_key(claim)), []).append(claim)
    conflicts: list[Conflict] = []
    for (key, _unit) in sorted(groups):
        group = groups[(key, _unit)]
        supports = [c for c in group if _support(_attr(c, "support", "support")) == Support.SUPPORT.value]
        rebuttals = [c for c in group if _support(_attr(c, "support", "support")) == Support.REBUTTAL.value]
        if not supports or not rebuttals:
            continue
        involved: list[Claim] = []
        for support in supports:
            for rebuttal in rebuttals:
                left, right = claim_date(support), claim_date(rebuttal)
                if left is None or right is None:
                    involved.extend([support, rebuttal])
                    continue
                if abs(util.months_between(min(left, right), max(left, right))) <= max_months:
                    involved.extend([support, rebuttal])
        involved = list({str(_attr(c, "claim_id", "")): c for c in involved}.values())
        if not involved:
            continue
        claim_ids = tuple(sorted({str(_attr(c, "claim_id", "") or "") for c in involved} - {""}))
        conflict = Conflict(
            conflict_id=util.make_id("CF", run_id, opportunity_id, key, claim_ids),
            run_id=str(run_id), opportunity_id=str(opportunity_id),
            judgment_key=key, claim_ids=claim_ids, status="open",
            created_at=now or "",
        )
        conflicts.append(conflict)
        for claim in involved:
            claim.status = ClaimStatus.CONFLICT
            claim.reason_code = RC.R_CONFLICT
            reasons = list(claim.reasons or ())
            if RC.R_CONFLICT not in reasons:
                reasons.append(RC.R_CONFLICT)
            claim.reasons = tuple(reasons)
    return conflicts


# --------------------------------------------------------------------------- #
# qualification (delegates to the decision layer; single implementation)
# --------------------------------------------------------------------------- #
def qualification(
    opportunity: Opportunity, entity: Entity | None, claims: Sequence[Claim], config: Config
) -> dict:
    """Qualification detail: identity (academic) or revenue (industry)."""
    from ..decision.scoring import qualification_detail

    return qualification_detail(opportunity, entity, claims, config)


__all__ = [
    "GROUP_SCOPE_FACT_CLASSES",
    "QUALIFICATION_FACT_CLASSES",
    "VerifyContext",
    "WINDOW_EVENT_FACT_CLASS",
    "anchor_fact_classes",
    "claim_id_for",
    "detect_conflicts",
    "qualification",
    "verify_batch",
    "verify_claim",
    "window_months_for",
]
