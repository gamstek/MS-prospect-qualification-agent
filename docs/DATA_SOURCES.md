# 数据来源与检索卡映射（DATA_SOURCES）

来源和检索卡分别登记在 `config/sources/sources.v1.json` 与 `config/cards/cards.v1.json`，
当前共 36 个来源、30 张检索卡。加载器检查基线卡号 Q01–Q26 与基线来源编号（S01–S28 中保留的 22 个）
齐全，并校验卡片引用的来源都存在。S29 与 S31–S43 为当前实现扩展编号，不作基线要求。

- `connector` 记录声明的适配器。在线批次记录实际路由。S03/S04 走学术索引，S31/S32 使用项目内置
  论文检索 MCP，S11 使用巨潮公开披露检索，S29 与公开入口的定域发现使用博查。
- `tool_capability_snapshot()` 保存本批连接器。公开入口统一走 `web_discovery`：有 `BOCHA_API_KEY`
  时自动发现并读正文，无凭据或权限时返回 `blocked` 并保留原因；检索线索经 `read_document`
  取得原件后才能进入证据核验，不做人工转派。
- `supports` 描述**连接器实际能查的范围**：`web_discovery` 来源登记 `query_template`、
  `query_hints` 与 `per_source_limit`；其余来源登记实际过滤字段与单源上限。
- 离线回放（`offline` 连接器与 `fixtures/`）只用于离线测试与重放，不改变任何来源的适配状态，
  也不把回放内容当作线上证据。
- `config/thresholds.v1.json` 将默认时间窗设为近 36 个月，项目和背景最多回看 60 个月。
  采购窗口优先查近 12 个月，再按公告实际截止日追版本。评分使用已核证据所支持的锚点。

## 1. 来源总表

| 编号 | 名称 | 入口 | 连接器 | 可读层级 | 时间窗 | 访问条件与限制 | 适配状态 | 补证用法 |
| - | - | - | - | - | - | - | - | - |
| S01 | ORCID | [orcid.org](https://orcid.org/) | web_discovery | metadata | 当前任职状态，以最近公开主页为准 | 博查全网发现（ORCID 域优先）；自动读取命中页正文抽取 iD、任职与曾用名；不采集私人邮箱或电话 | **已适配（博查发现）** | Q01 身份、别名与任职 |
| S02 | ROR 机构注册表 | [ror.org/registry](https://ror.org/registry) | web_discovery | metadata | 当前机构注册状态 | 博查全网发现（ROR 域优先）；按单位名检索并自动读原件核 ROR ID 与规范名 | **已适配（博查发现）** | Q01 机构消歧与别名合并 |
| S03 | OpenAlex 检索说明 | [api.openalex.org/works](https://api.openalex.org/works) | openalex | abstract | 近 3 年，历史方法最多回看 5 年 | 匿名和鉴权请求均适用 OpenAlex 配额。可配置 `MCA_OPENALEX_API_KEY` 或 `OPENALEX_API_KEY`，每源 ≤100 | **已适配（默认启用）** | Q02/Q03/Q06/Q17–Q19、Q21–Q23 的方法与实物边界 |
| S04 | Crossref REST 元数据 | [api.crossref.org/works](https://api.crossref.org/works) | crossref | metadata | 近 3 年（同 S03） | 官方 API；须带可识别 UA 与 mailto；摘要仅在登记时存在；rows 上限 1000，本批每源 ≤100 | **已适配（默认启用）** | Q02/Q03/Q26 的 DOI 与元数据、反证检索 |
| S05 | 国家自然科学基金委公开项目查询说明 | [nsfc.gov.cn 检索说明](https://www.nsfc.gov.cn/p1/2961/2962/3648/cx.html) | web_discovery | metadata | 近 3–5 年，逐项查项目期 | 博查发现项目公告后自动读正文；按项目号、承担单位与结题公示核对；按人检索字段受限 | **已适配（博查发现）** | Q05 项目、经费与结题 |
| S07 | 大型科研仪器国家网络管理平台 | [nrii.org.cn](https://nrii.org.cn/) | web_discovery | article_text | 近 3 年，触达前复核活动状态 | 博查按仪器名/单位发现公开说明与预约页并自动读正文；预约门槛不等于长期利用率 | **已适配（博查发现）** | Q04/Q16 共享平台与已购资产 |
| S08 | 高校公共共享仪器设备目录 | 按高校和设备发现官网 | shared_instrument | metadata | 以公开目录的实际日期为准 | 博查定位学校平台，再从官网识别设备链接和登记字段。目录项支持登记事实，预约、在用和排队由运行原件核查 | **已适配（默认启用）** | Q03/Q04/Q17/Q18/Q22/Q26 设备与排期 |
| S09 | 中国政府采购网采购意向 | [cgyx.ccgp.gov.cn 意向检索](https://cgyx.ccgp.gov.cn/cgyx/pub/projSearch) | web_discovery | metadata | 优先近 12 个月 | 博查按采购人/标的发现意向页并自动读正文；意向仅为初步安排，预算与时间以正文为准 | **已适配（博查发现）** | Q14/Q15 采购意向与窗口 |
| S10 | 全国公共资源交易平台 | [ggzy.gov.cn 交易公告](https://www.ggzy.gov.cn/deal/dealList.html) | web_discovery | full_text | 优先近 12 个月，按截止日追版本 | 博查按项目编号/包号发现公告并自动读正文；注意镜像站与转载，以原始发布为准 | **已适配（博查发现）** | Q12/Q14/Q15/Q16/Q24/Q26 公告、窗口与改造 |
| S11 | 巨潮资讯上市公司公告 | [cninfo.com.cn](https://www.cninfo.com.cn/) | cninfo | full_text | 最近完整财年＋近 3 年趋势 | 年报/公告 PDF 公开；核财年、币种与集团/单体口径 | **已适配（默认启用）** | Q08/Q09/Q11/Q12/Q13/Q16/Q20/Q26 公告与年报 |
| S14 | WIPO PATENTSCOPE | [wipo.int/patentscope](https://www.wipo.int/en/web/patentscope) | web_discovery | full_text | 按公开日看近 5 年 | 博查按申请人/主题发现专利页并自动读正文；同族与优先权另核；批量下载按服务条款 | **已适配（博查发现）** | Q10 专利同族与实施例 |
| S15 | 欧洲专利局专利族定义 | [epo.org 专利族说明](https://www.epo.org/en/searching-for-patents/helpful-resources/first-time-here/patent-families) | web_discovery | article_text | 仅口径参考，无时间窗 | 博查发现专利族说明页并自动读正文；只定义口径，不能当作客户专利清单 | **已适配（博查发现）** | Q10 专利族口径 |
| S16 | 企业官方招聘与实验室岗位 | 博查全网发现 | web_discovery | article_text | 岗位优先近 12 个月 | 博查按单位发现职位页并自动读正文；核地点、时间与是否在招；岗位数不计采购意愿 | **已适配（博查发现）** | Q11 招聘与既有系统 |
| S18 | 国家标准全文公开系统 | [openstd.samr.gov.cn 全文公开](https://openstd.samr.gov.cn/bzgk/gb/) | web_discovery | full_text | 现行有效版本（含实施日期） | 博查发现标准页并自动读在线正文；部分标准仅在线阅读；不能凭一条标准判断客户已采用 | **已适配（博查发现）** | Q13/Q19/Q21/Q23 标准方法 |
| S19 | 生态环境部环境影响评价公众参与办法 | [mee.gov.cn 公众参与办法](https://www.mee.gov.cn/gzk/gz/202112/t20211211_963803.shtml) | web_discovery | full_text | 项目公示/审批期；办法按现行版本 | 博查按项目名/地点发现国家与地方公示并自动读正文；环评不能推断仪器采购 | **已适配（博查发现）** | Q08/Q12 场所与建设阶段 |
| S20 | 欧委会 CORDIS Projects & results | [cordis.europa.eu/projects](https://cordis.europa.eu/projects) | web_discovery | metadata | 项目有效期 | 博查发现 CORDIS 项目页并自动读原件；核资助编号、参与方与期限；境外证据不改变法律主体归属 | **已适配（博查发现）** | Q07/Q25 境外项目与角色 |
| S21 | 欧委会 TED 采购公告说明 | [TED 说明页](https://single-market-economy.ec.europa.eu/single-market/public-procurement/digital-procurement/tenders-electronic-daily_en) | web_discovery | metadata | 标包截止时区 | 博查发现 TED 说明/公告页并自动读原件；核 lot/award 字段与截止时区 | **已适配（博查发现）** | Q15/Q25 境外采购窗口 |
| S22 | NSF Award Search | [nsf.gov/award-search](https://www.nsf.gov/funding/award-search) | web_discovery | metadata | 项目期 | 博查发现获奖记录并自动读原件；award 指资助而非采购中标 | **已适配（博查发现）** | Q07/Q25 境外资助与承担方 |
| S24 | 美国 SEC EDGAR | [sec.gov/search-filings](https://www.sec.gov/search-filings) | web_discovery | full_text | 最近完整财年＋近 3 年 | 博查发现申报文件并自动读全文；核财年与分部口径 | **已适配（博查发现）** | Q09/Q25 境外财年与分部 |
| S25 | Zenodo DOI 版本说明 | [Zenodo 版本说明](https://support.zenodo.org/help/en-gb/1-upload-deposit/97-what-is-doi-versioning) | web_discovery | article_text | 版本与发布日，按 DOI 版本 | 博查发现 Zenodo 条目或版本说明并自动读正文；核版本与许可 | **已适配（博查发现）** | Q06/Q26 数据与代码版本 |
| S27 | SiLA 官方标准 | [sila-standard.com/standards](https://sila-standard.com/standards/) | web_discovery | article_text | 标准现行版本 | 博查发现标准说明页并自动读正文；只作接口术语参考，不能证明客户设备支持 SiLA | **已适配（博查发现）** | Q06/Q24 接口标准 |
| S28 | OPC Foundation 的 OPC UA LADS | [opcfoundation.org LADS](https://opcfoundation.org/markets-collaboration/lads/) | web_discovery | article_text | 标准现行版本 | 博查发现标准说明页并自动读正文；只作 OPC UA LADS 背景参考，不能证明客户已部署 | **已适配（博查发现）** | Q24 接口背景与术语 |
| S29 | 博查中文网页搜索 | [api.bocha.cn](https://api.bocha.cn/) | bocha | metadata | 按公告/新闻实际时间；优先近 3 年，历史项目可回看 | API；需 `BOCHA_API_KEY`；中文网页/公告发现；摘要仅作线索，官方原文/附件须 read_document 核验；无 Key 时 blocked；只自动读取 gov.cn/edu.cn/ac.cn 等官方域 | **已适配（默认启用，发现层）** | Q01/Q05/Q06/Q08/Q14/Q15/Q26 的中文公告、项目、团队与反证线索 |
| S31 | Google Scholar | [scholar.google.com](https://scholar.google.com/) | paper_mcp | metadata | 原件公开日 | 内置 MCP 请求公开搜索入口，遇访问限制或会话跳转记录来源状态 | 已适配（默认启用） | Q02 论文及原件定位 |
| S32 | arXiv | [arxiv.org](https://arxiv.org/) | paper_mcp | abstract | 批次证据窗 | 内置 MCP 调用公开 Atom API，可按英文署名和提交日期检索预印本 | 已适配（默认启用） | Q02 预印本、方法及实物线索 |
| S33 | 高校院系官方师资与项目目录 | 按姓名和单位发现官网 | institution_directory | article_text | 当前目录状态，项目按公告日 | 用高校官网的页面标题、发布单位或主站核对归属，再找师资、同课题负责人和实验室原件。日期取候选原件自身 | 已适配（默认启用） | Q01/Q04/Q05 身份、平台与项目 |
| S36 | 企业官网执行单元与项目动态 | 博查动态发现（支持按需扩展站内表单） | company_site_directory | article_text | 近 3 年，按报道公开日 | 默认通过通用网页发现动态定位目标企业官网原件；亦可按需在配置中扩展站内表单；归属以正文为准 | 已适配（默认启用） | Q08 基地、执行单元与建设动态 |
| S34 | 广东招标采购网公开公告 | [gdzbcg.com.cn](https://gdzbcg.com.cn/list.php) | procurement_publisher | article_text | 优先近 12 个月 | 地域可选源（`scope=regional`）：仅在主体/基地/标题命中广东地域或显式指定时触发；列表提示不作为采购窗口 | 已适配（地域按需） | Q14/Q15 采购公告与窗口 |
| S35 | 诚E招电子采购交易平台公开公告索引 | [chengezhao.com](https://www.chengezhao.com/cms/search.json) | chengezhao_procurement | article_text | 优先近 12 个月 | 公开索引只提供标题和链接；采购人、项目编号、金额及窗口以正文核实 | 已适配（默认启用） | Q14/Q15 采购公告与窗口 |
| S37 | 广东省公共资源交易平台公开工程建设公告 | [ygp.gdzwfw.gov.cn](https://ygp.gdzwfw.gov.cn/ggzy-portal/) | guangdong_public_trading | article_text | 默认近期；确切公开日可追同项目 | 地域可选源（`scope=regional`）：仅在命中广东地域、广东交易项目号或站点码时触发；正文核交易分类与标包 | 已适配（地域按需） | Q14/Q15 标包、结果与合同 |
| S38 | 北京市科委公开立项公告检索 | [kw.beijing.gov.cn](https://kw.beijing.gov.cn/so/seek-app-api/search) | grant_directory | metadata | 按立项年度 | 地域可选源（`scope=regional`）：仅在命中北京地区或已读原件北京立项线索时触发，按同一表行复核 | 已适配（地域按需） | Q05 地方立项与经费 |
| S39 | 开放论文方法、结果与补充材料 | [Europe PMC](https://www.ebi.ac.uk/europepmc/webservices/rest)、[Figshare](https://docs.figshare.com/) | open_paper_methods | full_text / article_text | 依据原件公开日期 | 按已发现的 DOI 或 PMCID 查开放正文。档案无全文时，按原论文 DOI 查公开补充 PDF。 | 已适配（默认启用） | Q02 方法与结果原件 |
| S40 | 实验室和质检运行公开原件 | [api.bocha.cn](https://api.bocha.cn/) | lab_operations | article_text | 近 3 年 | 通过已登记网页发现接口定位官方送样、仪器状态和实验室运行原件；同校制度与模板只作背景 | 已适配（默认启用） | Q04 送样、仪器状态与周转 |
| S41 | 同一项目验收、运行与披露原件追溯 | [api.bocha.cn](https://api.bocha.cn/) | project_trace | article_text | 按项目阶段与公开日 | 只从已读预算行或基地项目原件启动精确追证；分开制造、环评验收、募资结项、计量与运行 | 已适配（默认启用） | Q26 同项目反证与阶段 |
| S42 | 中国建材集团公开招采公告 | [c.cnbm.com.cn](https://c.cnbm.com.cn/cnbm-portal-view/) | cnbm_procurement | article_text | 优先近 12 个月 | 由已核公司或子公司法人查找招采原件；公开列表与正文核对编号、法人与时间 | 已适配（默认启用） | Q15/Q26 招采结果与反证 |
| S43 | 地方科研项目与校地共建原件 | [gov.cn](https://www.gov.cn/) | regional_projects | article_text | 近 3–5 年，按批复/公告日 | 分查地方批复或正式重点名单、共建、具名拨款和采购，须回读正式发布方原件 | 已适配（默认启用） | Q05 地方资助与共建平台 |

## 2. 来源分组

### 2.1 本批可自动调用（已适配且默认启用，`enabled_by_default=true`）

| 编号 | 连接器 | 能力 | 上限与状态映射 |
| - | - | - | - |
| S03 | openalex | `/works` 检索、作者/机构归属、`from_publication_date` 等过滤、游标分页、摘要重建 | 每源 ≤100；有记录 ok、明确 0 条 empty、429/5xx/超时 degraded、403/验证码 blocked |
| S04 | crossref | `/works` 检索、DOI 元数据、`from-pub-date` 等过滤、页码分页 | 每源 ≤100；摘要可能缺失；失败不得折叠为空结果，按 degraded/blocked 记录 |
| S01、S02、S05、S07、S09、S10、S14、S15、S16、S18、S19、S20、S21、S22、S24、S25、S27、S28 | web_discovery | 按对象/单位与来源词做博查全网发现；登记域命中优先，非登记域只作替代线索；命中页由 `read_document` 自动读取正文 | 每源 ≤8；无 Key/401/403 blocked；429/5xx/超时 degraded；空结果 empty；发现结果不直接进证据 |
| S08 | shared_instrument | 从公开检索发现高校目录，按实际页面链接回读设备登记 | 单次最多保留 4 条设备候选，运行与预约另核 |
| S11 | cninfo | 按证券代码或企业名定位披露公告和年报 PDF | 每源 ≤20，原件独立读取 |
| S29 | bocha | 博查中文网页/公告发现；标题/URL/摘要/站点/日期；官方域优先排序、URL 去重 | 无 Key/401/403 blocked；429/5xx/超时/畸形响应 degraded；空结果 empty；发现结果不直接进证据 |
| S31、S32 | paper_mcp | Google Scholar 与 arXiv 学术检索，可逐源看到实际查询和返回 | 项目自带 stdio 服务。Scholar 每源 ≤5，arXiv 每源 ≤8 |
| S33 | institution_directory | 发现官网师资和项目原件，核原件发布方及精确姓名 | 单次最多保留 8 条候选，以原件日期为准 |
| S34 | procurement_publisher | 发布方公开列表按采购人与同标的检索 | 每源 ≤10；列表不当作采购窗口 |
| S35 | chengezhao_procurement | 公开索引按采购人/项目号检索 | 每源 ≤10；标题链接只作线索 |
| S36 | company_site_directory | 公司官网按执行单元与主题检索 | 每源 ≤10；归属以正文为准 |
| S37 | guangdong_public_trading | 广东交易平台按题名/项目号/采购人查询 | 每源 ≤10；正文核时间与标包 |
| S38 | grant_directory | 北京科委公开立项清单检索 | 每源 ≤20；须回同一表行复核 |
| S39 | open_paper_methods | 按 DOI/PMCID 查开放方法、结果与公开补充材料 | 每次至多一个候选，检索和回读按请求计费 |
| S40 | lab_operations | 官方送样、仪器状态与实验室运行原件 | 每源 ≤10；同校制度只作背景 |
| S41 | project_trace | 从已读预算行/基地项目追同项目阶段 | 每源 ≤10；须回原文与主体 |
| S42 | cnbm_procurement | 中国建材招采按法人/项目检索 | 每源 ≤10；独立采购单独成包 |
| S43 | regional_projects | 地方批复、共建、拨款与采购分查 | 每源 ≤18；回读正式发布方原件 |

学术发现通道只用于定位待读文献与元数据；购买意愿、学者归属、商业判断仍须按检索卡与公开原件
另行核验。论文、预印本、索引与单位新闻按原始来源关系去重，同一研究事件不能叠加为独立来源。

### 2.2 公开入口的自动发现与替代（`web_discovery` 连接器）

S01、S02、S05、S07、S09、S10、S14、S15、S16、S18、S19、S20、S21、S22、S24、S25、S27、S28。

这些来源不再有“人工复核”分支：在线批次由博查按来源自己的 `query_template`（如
`{name} {unit} ORCID`、`{name} 环境影响评价 公示`）发起全网检索，命中后按登记域优先排序；
非登记域的命中只有在标题/摘要出现来源关键词时才保留为**替代线索**，并标记
`identifiers.substitute="open_web"`。随后宿主自动生成 `read_document` 任务读取正文，交给
阅读角色抽取候选事实并进入核验。缺 `BOCHA_API_KEY`、权限或余额时记 `blocked` 并保留原因，
不派人工、也不把摘要当成原文。接入参数见 `config/sources/sources.v1.json` 与 `docs/CONTRACTS.md`。

### 2.3 已移除的受限来源（2026-11-30）

S06、S12、S13、S17、S23、S26 因官方登录、实名、验证码或授权限制，无法直接取得可核信息，已从
来源表、卡片引用与加载器基线中移除。卡片侧仍有其他可达来源，明细见第 3 节。后续若要重新接入，
须先完成条款与权限评估并按 `connector` 契约实现适配器，不能在本文件虚构 API；接口契约见
`docs/CONTRACTS.md`。

## 3. 检索卡与来源映射

### 3.1 每张卡的首选来源（与 `config/cards/cards.v1.json` 一致）

| 卡号 | 任务 | 首选来源 | 主要补证用途 |
| - | - | - | - |
| Q01 | 身份与别名 | S33/S01/S02/S29 | 人/法人身份、任职、曾用名与机构归属 |
| Q02 | 机制与实物边界 | S03/S04/S31/S32/S39 | 实测与模拟、实物样品、仪器归属 |
| Q03 | 高通量合成到表征 | S03/S04/S08/S29 | 合成到表征链路、批次、样品流转和方法原件 |
| Q04 | 共享仪器与排期 | S08/S40/S33/S07 | 预约规则、送样、停机与周转 |
| Q05 | 科研项目、地方资助与校地共建平台 | S33/S43/S05/S29/S38 | 项目、课题、设备费、地方立项与结题 |
| Q06 | 真实的自动化基础与团队 | S03/S25/S27/S29/S40 | 控制脚本、ELN/LIMS、在用设备和数据回传 |
| Q07 | 跨机构项目和角色 | S20/S22 | 牵头/参与方、交付物与设施使用 |
| Q08 | 集团—基地—场所 | S29/S11/S19/S36 | 集团层级、基地、执行单元与场所 |
| Q09 | 收入与研发预算 | S11/S24 | 营收、研发费用率与披露口径 |
| Q10 | 配方迭代是否实测 | S14/S15/S29/S11 | 实施例、对比例、同单位中试和检测记录 |
| Q11 | 招聘与既有系统 | S16/S11 | 岗位、LIMS 与实验室自动化职责 |
| Q12 | 扩建与试产 | S19/S11/S10/S29 | 环评、备案、实验室改造与中试试运行 |
| Q13 | 质控与追溯 | S18/S11/S40 | 检验方法、留样复测、追溯和实际放行记录 |
| Q14 | 采购意向到正式文件 | S09/S10/S35/S29/S37/S34 | 意向、参数征询与正式公告 |
| Q15 | 采购反证及窗口复核 | S09/S10/S35/S21/S29/S37/S34/S42 | 更正、延期、中标、终止与验收 |
| Q16 | 已购设备的独立新机会 | S07/S10/S11 | 扩容、改造、维保与接口开发 |
| Q17 | 电池正负极与固态电解质 | S03/S08 | 配方矩阵、物相、电导与批次对齐 |
| Q18 | 多孔材料与催化剂 | S03/S08 | 吸附等温线、脱气排程与筛选 |
| Q19 | 高分子、涂层与薄膜 | S03/S18 | 共混配方、流变、涂膜与交联 |
| Q20 | 半导体与电子化学品 | S11 | 光刻胶/电子化学品、痕量检测 |
| Q21 | 纳米分散与浆料 | S03/S18 | 粒径、团聚、稳定性与重复分样 |
| Q22 | 金属合金与热处理 | S03/S08 | 成分梯度、热处理批次与硬度映射 |
| Q23 | 先进陶瓷与粉体 | S03/S18 | 粉体批次、烧结与物相复测 |
| Q24 | 接口与数据驻留 | S27/S28/S10/S29 | 接口标准、在用版本手册、导出和本地部署 |
| Q25 | 境外公告与资金交叉 | S20/S21/S22/S24 | 境外项目、采购结果与分部披露 |
| Q26 | 寻找能推翻结论的证据 | S04/S08/S10/S11/S25/S29/S41/S42 | 已投运/委外/更正/停用等反证 |
| Q27 | 实验室专项立项与改造 | S29/S10 | 专项立项、技改或试点原件、标的及时间窗 |
| Q28 | 实验与质控的实际运行基线 | S40/S29 | 实测周转、样品积压、复测批数与受阻工序 |
| Q29 | 在用设备与客户侧对接条件 | S40/S29 | 实际版本、接口验证、部署权限与安全条件 |
| Q30 | 实验室使用与试点决策职责 | S29/S10 | 使用部门、预算归口、采购和安全评审职责 |

### 3.2 每个来源关联的卡号（反向索引）

| 来源 | 关联卡号 |
| - | - |
| S01 | Q01 |
| S02 | Q01 |
| S03 | Q02、Q03、Q06、Q17、Q18、Q19、Q21、Q22、Q23 |
| S04 | Q02、Q03、Q26 |
| S05 | Q05 |
| S07 | Q04、Q16 |
| S08 | Q03、Q04、Q17、Q18、Q22、Q26 |
| S09 | Q14、Q15 |
| S10 | Q12、Q14、Q15、Q16、Q24、Q26、Q27、Q30 |
| S11 | Q08、Q09、Q10、Q11、Q12、Q13、Q16、Q20、Q26 |
| S14 | Q10 |
| S15 | Q10 |
| S16 | Q11 |
| S18 | Q13、Q19、Q21、Q23 |
| S19 | Q08、Q12 |
| S20 | Q07、Q25 |
| S21 | Q15、Q25 |
| S22 | Q07、Q25 |
| S24 | Q09、Q25 |
| S25 | Q06、Q26 |
| S27 | Q06、Q24 |
| S28 | Q24 |
| S29 | Q01、Q03、Q05、Q06、Q08、Q10、Q12、Q14、Q15、Q24、Q26、Q27、Q28、Q29、Q30 |
| S31 | Q02 |
| S32 | Q02 |
| S33 | Q01、Q04、Q05 |
| S34 | Q14、Q15 |
| S35 | Q14、Q15 |
| S36 | Q08 |
| S37 | Q14、Q15 |
| S38 | Q05 |
| S39 | Q02 |
| S40 | Q04、Q06、Q13、Q28、Q29 |
| S41 | Q26 |
| S42 | Q15、Q26 |
| S43 | Q05 |

## 4. 检索后读原件、混合排序与路由控制（2026-12 更新）

* 自动检索（OpenAlex/Crossref 等）只返回命中条目；宿主对没有原件版本的命中自动生成
  `read_document` 任务，由来源对应适配器读取并抽取标题/日期/摘要/作者机构，形成
  `DocumentVersion` 后才进入核验。读原件计入每机会/批次请求预算。
* **相关性过滤与低收益换路**：规则读者与检索相关性过滤先核验实体/机构与实验场景相关性，排除生活采购、无关学科等噪音；连续低收益且查询重复的入口自动抑制重查，并在满足条件时切换备用署名或开放原件路径（如 Q02/S39）。
* **边缘候选复判与本机排序**：在 S29 学术 Q27 与产业 Q08/Q27 主机会中，同主体、在期的弱词面候选可经受控模型复判；普通回读默认采用 `rules` 混合排序（BM25 + 概念特征 + 本机多语言 E5 向量 RRF 融合），普通长文默认 `hybrid` 分块选段，并支持可选本机 mMARCO 跨编码器精排（`MCA_READ_RERANKER=on`）。
* 域名白名单覆盖 `api.openalex.org`、`api.crossref.org`、`doi.org` 与各来源入口域名
  （`config/policy.v1.json`）；读取器仍只做只读访问，遇到登录/验证码/403 返回
  `blocked`，不由宿主绕过。
* 在线学术运行按需启动项目内置论文检索 MCP 并启用 S31/S32。`run --live --mcp` 还会把 S03/S04 交给 MCP，
  `--no-mcp` 关闭 MCP。命中后读取原件并核验。
* 已登记但未实现 robots.txt/条款协商与 `Retry-After` 精细退避；当前按域白名单 + 有限重试与熔断机制运行，条款风险需在接入前由合规确认。

## 5. 维护与校验

1. 基线卡号 Q01–Q26 与基线来源编号 S01–S28（去掉已移除的 S06/S12/S13/S17/S23/S26）作为冻结批次
   的兼容契约；新增来源使用独立编号，避免混用。`judgment_keys` 使用 `config/rubric.v1.json`
   已登记的键。`query_templates` 的模板变量只能是
   `{name}{legal_name}{unit}{site}{material}{direction}{project_ref}{buyer}{doi}{instrument}{sample}`，
   且必须能被 `str.format` 渲染。
2. `config/manifest.json` 的 `versions` 与各配置文件的 `version` 对应。
3. **加载校验**（在仓库根执行，解释器见 `docs/CONTRACTS.md` §0）：

   ```text
   python -c "import sys;sys.path.insert(0,'.');from mca_harness import config;c=config.load_config('config');print(len(c.cards),len(c.sources));print(sorted(c.cards)[0],sorted(c.cards)[-1])"
   ```

   期望输出 `30 36` 与 `Q01 Q30`，加载器会校验来源、判断键交叉引用和两轨权重。
4. **不把命中数当客户分**：本文件的来源只决定“去哪找、能读到什么层级、何时停止”，客户评分只使用
   核验后的原文事实；任何来源的证据同样必须能回到原文定位，否则只能登记为缺口。

> 2026-11-26 更新：Crossref（S04）在 Q02/Q03 等卡中优先使用 `query.author` 与实体上下文，
> 并对返回作者做后过滤；长中文 query 不再单独决定排序。中文机构名暂不做严格
> `query.affiliation`，避免 Crossref 返回 0；英文机构可使用该字段。
