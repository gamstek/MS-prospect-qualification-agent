"""Extract bounded source passages for human review without creating scoring facts."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from ..domain import Dimension, DocType, DocumentVersion, Entity, Opportunity, Track
from ..evidence.automation_scope import (
    PUBLIC_TRAINING_NEXT_STEP,
    PUBLIC_TRAINING_REASON,
    industrial_automation_context,
    laboratory_automation,
    public_instrument_training,
)
from ..evidence.financial_tables import is_issuer_rd_expense_disclosure
from ..tools.academic_identity import discovery_pinyin_name
from .information_types import InformationSignal

_WALL = re.compile(
    r"验证码|人机验证|安全验证|访问受限|captcha|cf-challenge|access denied|"
    r"checking your browser|verify you are human|enable javascript and cookies",
    re.IGNORECASE,
)
_NOISE = re.compile(
    r"搜索词|检索词|搜索结果|关键词[:：]|查询词|相关搜索|搜索建议|示例文本|"
    r"检索式|搜索关键词|检索关键词|查询条件|相关结果|填写说明|请填写|"
    r"通用模板|范本|模板下载|占位符|待填写|点击下载|采购意愿|"
    r"(?<!\w)(?:AND|OR)\s+[\x22(]|[+＋]\s*[\u3400-\u9fff]|site:|filetype:|intitle:|"
    r"search results|query[:：]|keywords?[:：]|[?？]",
    re.IGNORECASE,
)
_BOUNDARY = re.compile(
    r"[。！？；;!?]|\.(?=\s|$)(?<![Nn]o\.)(?<![Nn]os\.)(?<![A-Z]\.)|"
    r"\n[ \t]*\n|(?<=[，,\n])(?=.{0,12}(?:子公司|合作方|有限公司|本公司|基地))|"
    r"(?<=[，,\n])(?=\s*(?:公司|测试部|实验室|在建工程|本项目))|"
    r"\n(?=测试部经费|研发费用|署名[:：]|摘要[:：]|致谢[:：]|论文索引资助方|作者单位[:：])|"
    r"\n(?=.{0,35}(?:教授|学术报告|报告人|主讲人))"
)
_REFERENCE = re.compile(r"(?im)^[ \t#]*(?:参考文献|references|bibliography)[ \t]*\r?$")
_AFTER_REFERENCES = re.compile(
    r"(?im)^[ \t#]*(?:致谢|资助声明|经费来源|作者贡献|数据可用性|acknowledg(?:e)?ments?|"
    r"funding|author contributions?|data availability|supplementary information)\b"
)
_AFFILIATION = re.compile(r"大学|研究所|研究院|university|institute of", re.IGNORECASE)
_BYLINE = re.compile(r"(?im)^(?:署名|署名机构|affiliation)\s*[:：]([^\n|]+)\|([^\n]+)")
_SPEAKER = re.compile(
    r"(?:报告人|主讲人|主讲嘉宾|报告专家)[:：](?P<speaker>[^，,。；;、|]{2,30})|"
    r"(?P<professor>[\u3400-\u9fff]{2,6})教授(?=来校|应邀|作|做|主讲|报告|讲座|[:：]|"
    r".{0,24}学术报告)"
)
_TEAM_LEAD = re.compile(
    r"^(?!(?:本|该|其|我们|相关|联合|所属|各个|多个|所在|其他|另一|研究团队))"
    r"(?P<name>[\u3400-\u9fff]{2,4}?)(?:副教授|教授|研究员|博士)?的?(?:课题组|研究团队|团队)"
)
_PUBLIC_PLATFORM = re.compile(
    r"(?:大学|学校|校级|全校|公共|校内|校外).{0,12}(?:共享平台|公共平台|公共测试|"
    r"仪器共享|共享仪器|公共仪器|分析测试中心|公共实验平台|公共服务平台)|大型仪器共享平台"
)
_RELATED = re.compile(
    r"子公司|控股公司|参股公司|分公司|联营公司|合营公司|母公司|"
    r"联合单位|合作方|合作单位|合作团队|合作企业|合作伙伴|外协单位|受托方|"
    r"异地|外地|分厂|子企业|subsidiar(?:y|ies)|partner(?:'s)? (?:lab|company)",
    re.IGNORECASE,
)
_OTHER = re.compile(
    r"其他公司|另一家|其他企业|同行业|同行公司|可比公司|竞品|竞争对手|"
    r"其他团队|外校团队|其他学者|他校|另一团队|他人|其他课题组|其他单位|与本公司无关|无关联|"
    r"第三方公司|客户方|客户(?:自行|独立|负责)|供应商负责|曾任职|原任职|其他高校"
)
_COMPANY = re.compile(r"有限公司|股份公司|集团公司|有限责任公司")
_GROUP = re.compile(r"(?:本|全|整个)?集团(?:合并|整体|层面|统一|总部|公司|口径)?|合并口径")
_SITE = re.compile(r"基地|园区|分院|分部|厂区")
# A single domain word is insufficient. Pair a subject with an operation, a
# stated responsibility, a specific project, a constraint or a documented use.
_MATERIAL = re.compile(
    r"薄膜|膜层|晶片|多晶|锂电|钙钛矿|碳化硅|晶体|单晶|纳米|金属|合金|陶瓷|粉体|粉末|硅片|晶圆|电极|电池|"
    r"正极|负极|电解质|催化剂|涂层|涂料|树脂|高分子|聚合物|复合材料|"
    r"半导体|石墨|氧化物|纤维|浆料|玻璃|钢材|磁材|锂盐|碳材料|"
    r"\b(?:films?|crystals?|alloys?|ceramics?|polymers?|powders?|nano\w+|"
    r"electrodes?|batter(?:y|ies)|catalysts?|coatings?|oxides?|wafer[s]?|"
    r"graphene|semiconductors?|electrolytes?|composites?)\b",
    re.IGNORECASE,
)
_SAMPLE = re.compile(
    r"样品|样本|试件|试样|样片|基片|基底|载片|样条|样块|"
    r"\b(?:samples?|specimens?|substrates?|pellets?)\b",
    re.IGNORECASE,
)
_METHOD = re.compile(
    r"球磨|混料|配料|烧结|退火|煅烧|淬火|热处理|沉积|外延|溅射|涂布|"
    r"压片|切片|抛光|研磨|干燥|拉伸|衍射|光谱|能谱|电镜|显微|拉曼|"
    r"色谱|质谱|粒度|电化学|硬度|粘度|黏度|力学性能|循环性能|"
    r"(?<![a-z])(?:XRD|SEM|TEM|AFM|XPS|FTIR|HPLC|ICP-MS|EDS|Raman)(?![a-z])|"
    r"microscop|diffract|spectroscop|anneal|sinter|deposit(?:ed|ion)|"
    r"spin[- ]coat|sputter|polish|milling|tensile|epitax|chromatograph",
    re.IGNORECASE,
)
_WORK = re.compile(
    r"制样|制备|合成|生长|制得|配方|表征|(?:检测|测试|质检|研发|试验)(?!部|中心|室)|"
    r"检验|测量|测定|质控|中试|工艺|送样|送检|上机|进样|取样|复测|放行|"
    r"\b(?:prepar\w+|synthesi\w+|fabricat\w+|grown|characteri[sz]\w+|"
    r"test(?:ed|ing|s)?|measur\w+|experiment\w*|laborator\w+)\b",
    re.IGNORECASE,
)
_ACTION = re.compile(
    r"负责|承担|开展|完成|进行|采用|使用|委托|通过|用于|配备|配置|"
    r"主要职责|建立|制备了|研究方向|研究领域|研究开发|"
    r"\b(?:was|were|we|using|used|performed|conducted|carried out)\b",
    re.IGNORECASE,
)
_LAB = re.compile(
    r"实验室|试验室|测试部|检测部|质检部|质量部|分析中心|检测中心|测试中心|"
    r"研发中心|技术中心|中试|仪器|课题组|实验平台|科研平台|试验平台|"
    r"\b(?:lab(?:orator(?:y|ies))?|instruments?|equipment|facility|facilities)\b",
    re.IGNORECASE,
)
_CHAIN = re.compile(
    r"制样|取样|收样|采样|送检|送样|分样|留样|进样|上机|复测|签核|放行|"
    r"校准|交接|流转|样品交付|样品编号|结果回传|结果导出|数据导出|批次检验|"
    r"sample preparation|sample handling|calibrat|data export",
    re.IGNORECASE,
)
_LIMIT = re.compile(
    r"排队|积压|瓶颈|等待|周转|耗时|延误|延迟|周期长|停机|返工|重复录入|"
    r"手工录入|人工抄录|重复操作|复测率|重测|返测|误差过大|无法复现|"
    r"人工转录|手动录入|人工登记|重复测量|需复测|须复测|预约周期|"
    r"排期紧|预约已满|限时|每日限|须提前|需提前|至少提前|"
    r"(?:需|须|需要|耗费|平均|每批|每次|周期|时长).{0,10}\d+(?:分钟|小时|天|工作日)|"
    r"bottleneck|backlog|queued?|waiting time|time.consuming|manual entry|"
    r"turnaround|downtime|retest(?:ing)? rate",
    re.IGNORECASE,
)
_MANUAL_SAMPLE = re.compile(
    r"(?:逐[件个一份](?:人工|手动|手工)|(?:人工|手动|手工)逐[件个一份])"
    r"(?:装样|上样|进样|换样|制样|称量)"
)
_SHARED = re.compile(
    r"共享|共用|公共测试平台|公共平台|公共仪器|公共实验平台|仪器公共服务平台|开放预约|预约使用|"
    r"委托测试|对外开放|送样须知|"
    r"shared (?:facilit|instrument|equipment)|core facilit|user facilit",
    re.IGNORECASE,
)
_DIGITAL = re.compile(
    r"自动(?:化)?(?:进样|采集|控制|调节|测试|检测|扫描|记录|分析|配液|称量|"
    r"制样|加样|移液|上样|回传|分拣|采样|温控|测量|操作)|程序控制|闭环控制|"
    r"自动化工作流|自动化系统|(?:自动化?|智能化)(?:生产|制造)|(?:生产|制造)自动化|"
    r"(?:产线|生产线).{0,20}自动化|"
    r"程控|控制程序|控制脚本|控制软件|"
    r"电子实验记录|实验室信息管理系统|机器视觉|机械臂|"
    r"扫码|条码|二维码|(?<![a-z])(?:LIMS|ELN|MES|PLC|SCADA|LabVIEW)(?![a-z])|"
    r"controlled by (?:a )?computer|computer.controlled|"
    r"automati(?:c|cally|on).{0,20}(?:control|collect|record|"
    r"acqui|test|measur|sampl)|automated|autosampler|feedback control|"
    r"(?:software|script|python).{0,25}control|control.{0,25}(?:script|software|python)",
    re.IGNORECASE,
)
_OPERATING_LAB_SYSTEM = re.compile(
    r"(?:已(?:正式)?(?:上线|部署|启用|接入|应用|使用)|(?:正在|实际|目前)使用)"
    r"\s*(?:了\s*)?(?:LIMS(?![a-z0-9])|实验室信息管理系统)",
    re.IGNORECASE,
)
_INTERFACE = re.compile(
    r"数据回传|数据采集|导出|接入|对接|联锁|接口协议|样品架|载具|通信协议|"
    r"OPC[ -]?UA|Modbus|RS[- ]?232|CSV|(?<![a-z])API(?![a-z])|interlock|data acquisition|"
    r"sample holder|sample stage|serial port",
    re.IGNORECASE,
)
_PROJECT = re.compile(
    r"扩建|新建|建设|改扩建|改造|扩产|技改|在建|筹建|试点|拟建|"
    r"工程项目|建设工程|扩能|技改工程|改建|迁建|一期工程|二期工程|开工|投建|购置(?!费)|招标|中标|验收|"
    r"procurement|expansion|renovation|commissioning|construction",
    re.IGNORECASE,
)
_DEFINITION = re.compile(r"术语|名词解释|释义|定义为|是指|(?:^|\s)指\s|指的是")
_PRESCRIPTION = re.compile(r"(?:行业标准|指南|规范)(?:中|明确)?(?:规定|要求|建议|提出|指出)")
_BACKGROUND = re.compile(
    r"行业政策|产业政策|政策引导|指导意见|发展规划纲要|指南|指导目录|政策鼓励|"
    r"鼓励.{0,12}(?:建设|新建|改造)|规范条件|行动方案|行业标准|"
    r"市场需求|消费升级|需求升级|结构(?:性)?升级|市场趋势|行业趋势|"
    r"(?:原材?料|原辅料|大宗商品).{0,10}采购|采购.{0,12}(?:原材?料|原辅料|大宗商品)"
)
_PERFORMANCE = re.compile(r"(?:性能|硬度|粒度|强度).{0,15}(?:要求|指标|标准)")
_ASPIRATION = re.compile(r"质量目标|目标是|计划|拟将|拟建|拟设|尚未|将要|力争|应当|应建立")
_QUALITY_SYSTEM = re.compile(
    r"(?:建立|建有|实行|运行|实施|构建|健全).{0,12}质量(?:管理|控制|保证)?体系"
)
_TEST_FACILITY = re.compile(
    r"(?:配备|配置|设有|设立|建有|建成|拥有).{0,12}(?:(?:检测|检验|测试|分析)中心|实验室)"
)
_BATCH_CONTROL = re.compile(r"(?:批次|批间|各批).{0,18}(?:一致|稳定|均一|可追溯)")
_ITERATION = re.compile(
    r"(?:反复|重复|多批次|[多数两二三四五六七八九十2-9](?:轮|次)).{0,16}"
    r"(?:测试|试验|检测|测定|试测)"
    r".{0,32}(?:验证|复核).{0,32}(?:优化|调整|改进|修正)"
)
_OPERATION = re.compile(
    r"制样|制备|制成|合成|表征|测试(?!部|中心)|测量|测定|检测(?!部|中心)|检验|"
    r"球磨|烧结|压片|涂布|研磨|抛光|退火|混料|沉积|进样|送样|上机|复测|"
    r"\b(?:measured|tested|prepared|synthesi[sz]ed|characteri[sz]ed)\b",
    re.IGNORECASE,
)
_ASSET = re.compile(
    r"生产线|中试线|产线|试验线|生产基地|生产车间|试制线|研发平台|分析仪|测试仪|"
    r"自动化平台|实验设备|检测设备|检测系统|测试系统|实验中心|"
    r"pilot line|production line|test bench",
    re.IGNORECASE,
)
_GRANT = re.compile(
    r"(?:基金|资助|项目|课题|批准|合同|立项)(?:编号|号|代码)|"
    r"科研项目|科学基金|研究基金|科技专项|科技项目|科研基金|科技计划|重点研发计划|基金项目|"
    r"grants?\b|(?:award|project|funding|contract) (?:id|no|number)|"
    r"research fund|research council|science foundation|NSFC",
    re.IGNORECASE,
)
_CODE = re.compile(
    r"(?:编号|批准号|项目号|基金号|课题号|代码|基金|资助|计划|项目|"
    r"grants?|awards?|project|contract|funding|NSFC)"
    r"\s*(?:(?:nos?\.?|numbers?|id|为)\s*)?[:：#（(]?\s*"
    r"(?:[a-z][a-z./_-]{0,18}\d{2,}|\d{5,}|\d{4}[a-z]+\d+)",
    re.IGNORECASE,
)
_MONEY = re.compile(
    r"经费|预算|设备费|(?:仪器|设备)购置费|专项资金|项目投资|投资额|总投资|募集资金|拨款|"
    r"研发费用|研发支出|研发投入|限价|成交金额|budget|funding|allocation",
    re.IGNORECASE,
)
_AMOUNT = re.compile(r"\d[\d., ]*(?:万|亿|元|美元)|[¥￥$]\s*\d|(?:万元|人民币).{0,8}\d")
_DEPARTMENT_ROW = re.compile(
    r"(?:测试部|检测部|实验室|质检部|研发部).{0,8}(?:经费|预算|费用)"
    r"[\s:：|]*\d+(?:,\d{3})*(?:\.\d+)?(?:\s|[|。]|$)"
)
_POLICY = re.compile(
    r"数据(?:归属|权限|留存|保存|安全|保密|驻留|管理|出境|脱敏|访问|共享)|"
    r"原始记录|检测记录|审计追踪|审计日志|访问权限|操作权限|权限管理|"
    r"内网部署|本地部署|内网隔离|分级授权|保密协议|"
    r"质量体系|质量管理体系|数据不得|数据禁止|数据出厂|不得外传|禁止外传|质量追溯|批次追溯|可追溯|留样|双人复核|授权签字|"
    r"CNAS|ISO[ /-]*(?:IEC[ -]*)?17025|CMA(?![a-z])|伦理审批|"
    r"data (?:ownership|access|retention|availability|sharing)|"
    r"audit trail|access control|ethics (?:approval|committee)",
    re.IGNORECASE,
)
_REQUIRE = re.compile(
    r"必须|须|应当|应保存|受控|要求|不得|禁止|仅限|保留|保存|留存|审批|授权|执行|限制|遵守|"
    r"通过|获得|认可|认证|签署|可追溯|需经|方可|至少|不少于|存储|"
    r"shall|must|approved|restricted|available (?:on|upon)|permission|retained",
    re.IGNORECASE,
)

_REVIEW = {
    Dimension.DIRECTION: (
        "材料或实验任务的实际承担人、执行地点待核。",
        "核对论文方法与作者贡献、实验室职责原件或工艺试验记录。",
    ),
    Dimension.PAIN: (
        "流程限制或耗时的适用批次和实际影响待核。",
        "查同设备的预约、送样和复测台账，核对起止时间与异常原因。",
    ),
    Dimension.PURCHASING_POWER: (
        "经费归口、执行期和设备用途待核。",
        "按项目号或部门查立项批复、经费明细及设备预算表。",
    ),
    Dimension.AUTOMATION: (
        "控制或记录环节的部署范围与实际使用情况待核。",
        "查控制脚本版本、设备运行日志或系统操作记录。",
    ),
    Dimension.WILLINGNESS: (
        "项目实施范围、进度和实验环节待核。",
        "沿项目名称查建设批复、采购附件和后续变更或验收公告。",
    ),
    Dimension.INTEGRATION: (
        "样品交接、设备归属和实际接口条件待核。",
        "查制样与上机规程、共享设备清单及数据导出样例。",
    ),
    Dimension.COMPLIANCE: (
        "流程约束的适用单位和执行责任待核。",
        "查该实验室的质量手册、平台使用协议及数据授权与留存细则。",
    ),
}


def review_guidance(dimension: Dimension) -> tuple[str, str]:
    """Return the review question and next original to obtain for this dimension."""
    return _REVIEW[dimension]


def _iteration(value: str) -> bool:
    """Identify repeated test and revision cycles without inferring a bottleneck."""
    return bool(
        ("客户" in value or _SAMPLE.search(value))
        and _ITERATION.search(value)
        and not _ASPIRATION.search(value)
    )


def review_keys(dimension: Dimension, passage: str) -> tuple[str, ...]:
    """Suggest possible rubric keys from a single scoped passage, never a score.

    Args:
        dimension: The dimension already assigned during information collection.
        passage: One uninterrupted excerpt, without the reviewer or model's prose.

    Returns:
        Candidate keys for the reporting-only estimate. A generic cue alone cannot
        assert an operating instrument, an open tender or control over funds.
    """
    text = " ".join(passage.split()).casefold()
    if (
        not text
        or _NOISE.search(text)
        or _WALL.search(text)
        or re.search(
            r"不具备|尚未|暂无|没有|并无|未能|取消|终止|废标|已截止|已验收|已关闭|"
            r"不涉及|不适用|无法|禁止接入|未获批|未授权|无权|未部署|无经费|无预算|"
            r"尚无|暂未|未启用|未使用|未采用|未出现|未发生|不存在|不再|无需|无须|"
            r"\b(?:not|without|cancelled|canceled|terminated)\b",
            text,
        )
    ):
        return ()
    if _OTHER.search(text) or _RELATED.search(text) or _PRESCRIPTION.search(text):
        return ()
    lab = bool(_LAB.search(text))
    sample = bool(_SAMPLE.search(text))
    method = bool(_METHOD.search(text))
    material = bool(_MATERIAL.search(text))
    operation = bool(_OPERATION.search(text))
    if dimension is Dimension.DIRECTION:
        if material and method and operation and (sample or lab or _ACTION.search(text)):
            return ("DIR-MATERIAL-TASK", "DIR-PARTIAL", "DIR-MENTION")
        if (material and (method or operation)) or (method and (sample or lab)):
            return ("DIR-PARTIAL", "DIR-MENTION")
        return ("DIR-MENTION",) if material or method else ()
    if dimension is Dimension.PAIN:
        if re.search(
            r"产能|产量|产销|吨\s*/\s*年|无积压|无排队|未排队|无瓶颈|余量充足", text
        ):
            return ()
        if not _LIMIT.search(text):
            return ("PAIN-RULE-ONLY",) if sample and _MANUAL_SAMPLE.search(text) else ()
        if _SHARED.search(text) or re.search(r"须知|预约规则|须提前|至少提前", text):
            return ("PAIN-RULE-ONLY",)
        if not (sample or lab or method or _CHAIN.search(text)):
            return ()
        if re.search(r"积压|瓶颈|排队|重复录入|异常.{0,10}复测|返工|backlog|bottleneck", text):
            keys = ("PAIN-BOTTLENECK", "PAIN-PARTIAL-METRIC")
            if re.search(r"\d+(?:\.\d+)?\s*(?:天|小时|分钟|批|份|hours?|days?)", text):
                return (*keys, "PAIN-QUANT-HINT")
            return keys
        return ("PAIN-PARTIAL-METRIC",)
    if dimension is Dimension.PURCHASING_POWER:
        if (_GROUP.search(text) or re.search(r"营业收入|营收|总资产|产能|总投资", text)
                or is_issuer_rd_expense_disclosure(text)):
            return ()
        if _MONEY.search(text) and (_AMOUNT.search(text) or _DEPARTMENT_ROW.search(text)):
            if lab and re.search(r"拨付|获批|下达|核定|预算归口|经费归属", text):
                return ("PUR-UNIT-FUND", "PUR-AMOUNT-OWNER", "PUR-PROJECT-FUND")
            return ("PUR-PROJECT-FUND",)
        if _GRANT.search(text) and (_CODE.search(text) or re.search(r"获资助|获批", text)):
            return ("PUR-WEAK",)
        return ()
    if dimension is Dimension.AUTOMATION:
        if not laboratory_automation(text):
            return ()
        keys = ("AUT-MENTION",)
        operating_lab_system = any(
            _OPERATING_LAB_SYSTEM.search(clause) and laboratory_automation(clause)
            for clause in re.split(r"[，,。；;]", text)
        )
        if operating_lab_system or sample or method or operation or _CHAIN.search(text):
            keys += ("AUT-PARTIAL",)
            if not _ASPIRATION.search(text) and (
                operating_lab_system
                or re.search(
                    r"已(?:上线|部署|启用|接入|应用)|使用|采用|自动回传|in use|deployed", text
                )
            ):
                keys += ("AUT-IN-USE",)
                if re.search(r"样品(?:编号|id)|数据回传|仪器状态", text):
                    keys += ("AUT-TRACE-HINT",)
                if all(
                    re.search(pattern, text)
                    for pattern in (r"样品(?:编号|id)", "仪器状态", "数据回传", "维护责任|维护人")
                ):
                    keys += ("AUT-TRACEABLE",)
        return keys
    if dimension is Dimension.WILLINGNESS:
        if _BACKGROUND.search(text) or re.search(
            r"行业|政策|指导意见|工作方案|试点城市|已投产|已建成|已完工|中标|已交付", text
        ):
            return ()
        if not (_PROJECT.search(text) or re.search(r"采购|设备安装|扩容", text)):
            return ()
        if lab or method or re.search(r"检测设备|实验设备|分析仪|测试仪", text):
            if re.search(r"负责|承担|获批立项|已启动|正在实施", text):
                return ("WIL-TASK", "WIL-PARTIAL", "WIL-NEWS")
            return ("WIL-PARTIAL", "WIL-NEWS")
        return ("WIL-NEWS",) if material or _ASSET.search(text) else ()
    if dimension is Dimension.INTEGRATION:
        if _BACKGROUND.search(text) or re.search(r"标准|技术要求|行业指南|协议简介", text):
            return ()
        interface = bool(_INTERFACE.search(text))
        if interface and sample and _CHAIN.search(text) and (operation or method):
            return ("INT-CUSTOMER-EVIDENCE", "INT-PARTIAL", "INT-GENERIC")
        if (
            _iteration(text)
            or (sample and (operation or method or interface))
            or (len(set(_CHAIN.findall(text))) >= 2)
        ):
            return ("INT-PARTIAL", "INT-GENERIC")
        return ("INT-GENERIC",) if method or interface or _CHAIN.search(text) else ()
    if dimension is Dimension.COMPLIANCE and _POLICY.search(text):
        deployment = re.search(r"本地部署|内网部署|内网隔离|数据驻留|on-premises", text)
        access = re.search(r"数据权限|访问权限|分级授权|访问控制|access control", text)
        if deployment and access and re.search(r"数据归属|数据所有权|data ownership", text):
            keys = ("COM-REVIEWABLE", "COM-PARTIAL", "COM-GENERIC")
            if re.search(r"审计日志|审计追踪|日志留存|数据留存", text):
                keys += ("COM-CONTROL-HINT",)
            return keys
        if deployment or access:
            return ("COM-PARTIAL", "COM-GENERIC")
        return ("COM-GENERIC",)
    return ()


def _dimensions(value: str, academic: bool, topic: str) -> Iterator[Dimension]:
    """Require a second, local clue before returning a review dimension."""
    if not academic and (_DEFINITION.search(value) or _PRESCRIPTION.search(value)):
        return
    material = bool(_MATERIAL.search(value) or (topic and topic in value))
    sample = bool(_SAMPLE.search(value))
    lab = bool(_LAB.search(value))
    work = bool(_WORK.search(value))
    method = bool(_METHOD.search(value))
    action = bool(_ACTION.search(value))
    chain = _CHAIN.findall(value)
    shared = bool(_SHARED.search(value))
    process = len(set(chain)) >= 2
    asset = bool(_ASSET.search(value))
    operations = _OPERATION.findall(value) if not academic else []
    context_only = not academic and _BACKGROUND.search(value)
    background = context_only or (not academic and _PERFORMANCE.search(value))
    # A performance target can qualify an actual practice. Keep just that practice
    # when the surrounding sentence would otherwise be filtered as background.
    disclosed = not academic and not context_only
    iteration = disclosed and _iteration(value)
    quality = (
        disclosed
        and _QUALITY_SYSTEM.search(value)
        and _TEST_FACILITY.search(value)
        and _BATCH_CONTROL.search(value)
        and not _ASPIRATION.search(value)
    )
    if background and not ((operations and action and (sample or lab)) or (lab and process)):
        if quality:
            yield Dimension.COMPLIANCE
        if iteration:
            yield Dimension.INTEGRATION
            yield Dimension.PAIN
        return
    project = bool(
        _PROJECT.search(value)
        or (
            ("采购" in value or "升级" in value)
            and (lab or asset or re.search(r"设备|仪器|系统|平台|测试机|显微镜", value))
        )
    )
    context = material or sample or lab or method or work or asset or bool(chain)

    if (
        (material and (work or method or asset))
        or (method and (sample or work or action))
        or (work and action and (lab or sample))
        or (lab and process)
        or (material and re.search(r"研究方向|研究领域|重点研究|主要研究", value))
    ):
        yield Dimension.DIRECTION
    if (
        iteration
        or (sample and _MANUAL_SAMPLE.search(value))
        or (sample or lab or method or work or chain or shared)
        and (_LIMIT.search(value) or re.search(r"(?:异常|不合格|失败).{0,15}复测", value))
    ):
        yield Dimension.PAIN

    if (
        (
            academic
            and _GRANT.search(value)
            and (
                _CODE.search(value)
                or re.search(
                    r"获资助|得到.{0,30}资助|受到.{0,30}资助|基金资助|获批|主持.{0,20}项目|"
                    r"funded by|supported by",
                    value,
                    re.IGNORECASE,
                )
            )
        )
        or _DEPARTMENT_ROW.search(value)
        or (not academic and is_issuer_rd_expense_disclosure(value))
        or (
            _MONEY.search(value)
            and (
                lab
                or asset
                or (project and (material or method or work))
                or (academic and re.search(r"课题|项目|科研|设备费|研究|基金", value))
                or (not academic and re.search(r"研发(?:费用|支出|投入)", value))
            )
            and (_AMOUNT.search(value) or re.search(r"安排|拨付|用于|下达|获批|投入使用", value))
        )
    ):
        yield Dimension.PURCHASING_POWER

    digital = bool(_DIGITAL.search(value))
    if (
        (not academic and _QUALITY_SYSTEM.search(value) and _TEST_FACILITY.search(value))
        or (academic and public_instrument_training(value))
        or (
            digital
            and (
                context
                or action
                or (not academic and industrial_automation_context(value))
                or re.search(
                    r"上线|部署|在用|运行|录入|回传|温度|压力|流量|temperature|pressure|flow rate",
                    value,
                )
            )
        )
    ):
        yield Dimension.AUTOMATION
    if (
        not background
        and (project or ("工程" in value and "项目" in value))
        and (lab or asset or method or (material and not academic))
    ):
        yield Dimension.WILLINGNESS
    if (
        iteration
        or process
        or (shared and (lab or method or chain))
        or (academic and method and (work or sample or material or action))
        or (operations and (sample or (method and (lab or action or len(set(operations)) > 1))))
        or (sample and work and action)
        or (context and _INTERFACE.search(value))
        or (chain and (lab or sample) and (action or digital or _REQUIRE.search(value)))
    ):
        yield Dimension.INTEGRATION
    if (
        quality
        or _POLICY.search(value)
        and (
            (
                context
                or digital
                or re.search(
                    r"原始记录|数据(?:留存|驻留|出境|访问|不得|禁止)|审计日志|访问权限|伦理审批|"
                    r"data (?:ownership|access|retention|availability|sharing)|audit trail|ethics",
                    value,
                )
            )
            and (
                _REQUIRE.search(value)
                or re.search(r"内网部署|本地部署|审计追踪|双人复核|禁止外传|不得外传", value)
            )
        )
    ):
        yield Dimension.COMPLIANCE


def _compact(value: str) -> str:
    return "".join(value.casefold().split())


@dataclass(frozen=True)
class _Scope:
    names: tuple[str, ...]
    units: tuple[str, ...]
    academic: bool
    shared_only: bool = False

    def named(self, value: str) -> bool:
        return any(name in value for name in self.names)

    def affiliated(self, value: str) -> bool:
        return any(unit in value for unit in self.units)


def _subject(
    text: str,
    entity: Entity,
    opportunity: Opportunity,
    document: DocumentVersion | None,
    snippet: bool,
) -> _Scope | None:
    """Check literal subject anchors and keep indexed authors tied to their own units."""
    academic = entity.track is Track.ACADEMIC
    names = [entity.canonical_name, *entity.aliases]
    units = [entity.primary_unit or opportunity.execution_unit, *opportunity.unit_aliases]
    heading = ""
    if document and not snippet:
        heading = f"{document.title}\n{document.publisher}"
        info = document.identifiers or {}
        if academic and info.get("author_affiliation_status") in {"mismatch", "conflict"}:
            return None
        if (
            academic
            and entity.primary_unit
            and (info.get("matched_institution") == entity.primary_unit)
        ):
            units.extend(info.get("matched_institution_names") or ())
    if academic:
        names.append(discovery_pinyin_name(entity.canonical_name) or "")
    else:
        sites = [opportunity.site, opportunity.execution_unit, *opportunity.unit_aliases]
        units = [unit for unit in sites if unit and _SITE.search(unit)]
        names.extend(alias for alias in opportunity.unit_aliases if not _SITE.search(alias))
    scope = _Scope(
        tuple(dict.fromkeys(_compact(n) for n in names if len(n.strip()) >= 2)),
        tuple(_compact(u) for u in units if isinstance(u, str) and u.strip()),
        academic,
    )
    body = _compact(text)
    title = _compact(heading)
    named = scope.named(body) or scope.named(title)
    if not academic:
        return scope if named else None
    if not named:
        if (
            not snippet
            and (scope.affiliated(body) or scope.affiliated(title))
            and (_SHARED.search(text) or _PUBLIC_PLATFORM.search(heading))
        ):
            return _Scope(scope.names, scope.units, True, shared_only=True)
        return None
    if _BYLINE.search(text) and not any(
        scope.named(_compact(row[1])) and scope.affiliated(_compact(row[2]))
        for row in _BYLINE.finditer(text)
    ):
        return None
    if scope.affiliated(body) or scope.affiliated(title):
        if snippet and any("大学" in unit for unit in scope.units):
            remainder = body
            for unit in scope.units:
                remainder = remainder.replace(unit, "")
            if "大学" in remainder:
                return None
        if any(
            scope.named(_compact(part))
            and _AFFILIATION.search(part)
            and not scope.affiliated(_compact(part))
            for part in re.split(r"[。；;\n]", text[:3000])
            if snippet or re.search(r"大学|研究所|研究院", part)
        ):
            return None
        return scope
    # English full text may have no known translation for the input unit.
    if (
        not snippet
        and document
        and document.doc_type is DocType.PAPER
        and entity.primary_unit
        and re.search(r"[\u3400-\u9fff]", entity.primary_unit)
        and not re.search(r"大学|研究所|研究院", text + heading)
    ):
        return scope
    return None


def document_scope(
    text: str, *, entity: Entity, opportunity: Opportunity, document: DocumentVersion
) -> str:
    """Classify a retained source by its subject, without evaluating any claim."""
    scope = _subject(text, entity, opportunity, document, snippet=False)
    if scope is None:
        return "unknown"
    return "separate" if scope.shared_only else "main"


def _passages(text: str) -> Iterator[tuple[int, str]]:
    """Scan original offsets once and overlap windows only for oversized sentences."""
    start = 0
    for boundary in _BOUNDARY.finditer(text):
        yield from _windows(text, start, boundary.end())
        start = boundary.end()
    yield from _windows(text, start, len(text))


def _windows(text: str, start: int, end: int) -> Iterator[tuple[int, str]]:
    while start < end:
        raw = text[start : min(end, start + 180)]
        value = raw.strip()
        if value:
            yield start + len(raw) - len(raw.lstrip()), value
        if start + len(raw) == end:
            break
        start += 120


def _locator(document: DocumentVersion | None, start: int, size: int) -> str:
    location = f"字符 {start + 1}–{start + size}"
    if document:
        for page, span in enumerate((document.identifiers or {}).get("pdf_page_ranges") or (), 1):
            if (
                isinstance(span, (tuple, list))
                and len(span) == 2
                and all(isinstance(point, int) for point in span)
                and span[0] <= start < span[1]
            ):
                return f"第 {page} 页，{location}"
    return location


def _local_scope(scope: _Scope, passage: str, current: str) -> str:
    """Carry a separate actor over following sentences until a subject reset."""
    value = _compact(passage)
    named = scope.named(value)
    if _OTHER.search(value):
        return "other"
    if _RELATED.search(value):
        return "separate"
    if scope.academic:
        # An institution can name multiple teams in one article. An explicit
        # change of team also scopes the following sentences until a reset.
        for part in re.split(r"[，,：:\n]", passage):
            clause = _compact(part)
            for unit in (*scope.units, "同校", "该校", "本校", "我校", "我院", "该院"):
                if clause.startswith(unit):
                    clause = clause[len(unit):]
                    break
            team = _TEAM_LEAD.match(clause)
            if team and team["name"] not in scope.names and team[0] not in scope.names:
                return "other"
        for speaker in _SPEAKER.finditer(value):
            if speaker["professor"]:
                if not speaker["professor"].removesuffix("副").endswith(scope.names):
                    return "other"
            elif not scope.named(speaker["speaker"]):
                return "other"
        if _PUBLIC_PLATFORM.search(value) and not named and "本课题组" not in value:
            return "separate"
        if (
            _AFFILIATION.search(value)
            and not scope.affiliated(value)
            and re.search(r"团队|课题组|教授|主持|负责|任职", value)
        ):
            return "other"
        if named or ("本课题组" in value and current != "other"):
            return "main"
    else:
        remainder = value
        for name in scope.names:
            remainder = remainder.replace(name, "")
        if _COMPANY.search(remainder):
            return "other"
        if _SITE.search(remainder):
            return "main" if scope.affiliated(value) else "separate"
        if _GROUP.search(remainder) or "合并报表" in remainder:
            return "group"
        if named or re.search(r"^(?:本公司|公司本部|发行人|本厂)", value):
            return "main"
    return current


_SIGNAL_PROTOTYPES = {
    Dimension.DIRECTION: (
        "材料科学实验研发、样品制备、性能表征、中试验证、配方优化与检测测试",
        "公司股票简称、证券代码、注册资本、法定代表人、工商登记封面信息",
    ),
    Dimension.AUTOMATION: (
        "实验室部署自动化控制软件、程序控制脚本、LIMS电子记录、自动进样或闭环数据回传",
        "仅列出仪器或设备名称、目录登记信息，未提及软件控制、脚本、自动运行或数据系统",
    ),
    Dimension.INTEGRATION: (
        "实验仪器或软件接口协议、样品载具规格、自动上下样对接、数据导出API与系统集成",
        "将制备完成的少量样品邮寄或备货给下游客户进行商业送样或试用",
    ),
}


def _passes_signal_semantics(dimension: Dimension, passage: str) -> bool:
    pair = _SIGNAL_PROTOTYPES.get(dimension)
    if pair is None:
        return True
    from ..runtime.retrieval_relevance import contrastive_semantic_match

    verdict = contrastive_semantic_match(passage, pair[0], pair[1])
    return verdict is not False


def extract_signals(
    text: str,
    *,
    entity: Entity,
    opportunity: Opportunity,
    document: DocumentVersion | None,
    snippet: bool = False,
) -> tuple[InformationSignal, ...]:
    """Locate reviewable passages from one opportunity-scoped source.

    Args:
        text: Exact retained text, or the search title and snippet.
        entity: Subject with its known names and primary unit.
        opportunity: Execution scope supplied by the caller.
        document: Fingerprint-checked source metadata, absent for search snippets.
        snippet: Require the search text itself to identify the subject.

    Returns:
        Up to two distinct passages per dimension and scope. Character ranges
        are one-based and inclusive. No scores or procurement judgments are made.
    """
    if (
        not text.strip()
        or entity.entity_id != opportunity.entity_id
        or (
            entity.track != opportunity.track
            or entity.run_id != opportunity.run_id
            or (document and document.run_id != entity.run_id)
        )
    ):
        return ()
    if _WALL.search(text[:1500]) or (
        document and (_WALL.search(document.title) or _NOISE.search(document.title))
    ):
        return ()
    if snippet and _NOISE.search(text):
        return ()
    sources = [(0, text)]
    if entity.track is Track.ACADEMIC and (references := _REFERENCE.search(text)):
        sources = [(0, text[: references.start()])]
        if after := _AFTER_REFERENCES.search(text, references.end()):
            sources.append((after.start(), text[after.start() :]))
    scope = _subject(sources[0][1], entity, opportunity, document, snippet)
    if scope is None:
        return ()
    selected: dict[tuple[Dimension, bool], list[tuple[int, str]]] = {}
    topic = (entity.material_direction or "").strip().casefold()
    if len(topic) < 2 or topic in {"材料", "新材料", "材料科学", "研究", "测试"}:
        topic = ""
    current = "main"
    title = document.title if document and scope.academic else ""
    if document and not snippet and _RELATED.search(document.title):
        current = "separate"
    for start, passage in (
        (base + offset, excerpt)
        for base, source in sources
        for offset, excerpt in _passages(source)
    ):
        local = _local_scope(scope, passage, current)
        if local == "group":
            continue
        current = local
        if (
            current == "other"
            or len(passage) < 8
            or _NOISE.search(passage)
            or _WALL.search(passage)
        ):
            continue
        if scope.shared_only and not (
            _SHARED.search(passage)
            or (_CHAIN.search(passage) and (_LAB.search(passage) or _METHOD.search(passage)))
        ):
            continue
        value = " ".join(passage.split()).casefold()
        if re.search(r"产能利用率|设计产能|产销率|销量|产量|营业收入|总营收", value) and not (
            _LAB.search(value) or _CHAIN.search(value)
        ):
            continue
        for dimension in _dimensions(value, scope.academic, topic):
            if not _passes_signal_semantics(dimension, passage):
                continue
            separate = current == "separate" or scope.shared_only
            if (dimension is Dimension.AUTOMATION and scope.academic
                    and public_instrument_training(f"{title}\n{passage}")):
                separate = True
            bucket = selected.setdefault((dimension, separate), [])
            if len(bucket) >= 2 or any(
                _compact(passage) == _compact(previous) or (offset + len(previous) > start)
                for offset, previous in bucket
            ):
                continue
            bucket.append((start, passage))

    signals = []
    for (dimension, separate), passages in selected.items():
        for start, passage in passages:
            reason, next_step = review_guidance(dimension)
            if dimension is Dimension.AUTOMATION:
                if scope.academic and public_instrument_training(f"{title}\n{passage}"):
                    reason = PUBLIC_TRAINING_REASON
                    next_step = PUBLIC_TRAINING_NEXT_STEP
                elif not scope.academic:
                    reason = industrial_automation_context(passage) or reason
            if (
                dimension is Dimension.PAIN
                and not scope.academic
                and _iteration(" ".join(passage.split()).casefold())
            ):
                reason = "可能属于正常迭代，实际工时待核，不能据此认定存在额外负担。"
                next_step = "查同批试样的测试、验证和改版记录，核对迭代频次与各轮工时。"
            if separate:
                reason = "涉及其他单位、平台或场地，须另查归属。" + reason
                next_step = "先查执行单位及项目关系原件。" + next_step
            elif scope.academic and document and document.doc_type is DocType.PAPER:
                reason = "须核作者署名单位和分工。" + reason
            signals.append(
                InformationSignal(
                    dimension,
                    passage,
                    _locator(document, start, len(passage)),
                    reason,
                    next_step,
                    separate,
                )
            )
    return tuple(signals)
