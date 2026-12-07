# Paper-search MCP × ars-codex 架构评审与设计复原

**评审范围**　2026-11-23，本机 Paper-search MCP 源码与安装环境、ars-codex 3.23.1、本机离线实验与公开规范。本文以文献发现和学术证据交接为主线。

## 0. 对象界定与证据盘点

【事实】本机 Codex 中的 `paper-search` 已启用，运行入口为本地 Python 模块 `paper_search_mcp.server --transport stdio`。实际导入路径指向本机源码，包元数据为 `paper-search-mcp 0.1.4`、MCP Python SDK `1.27.2`、FastMCP 包 `3.4.2`。服务入口实际从 `mcp.server.fastmcp` 导入 `FastMCP`。本地 `pyproject.toml` 的项目地址为 openags，避免将同名项目的工具声明混入。本地 `server.py` 的 SHA-256 为 `483c79fc1385f697d5a98dd701edf05e205a9b01db596c86c9c3d98875bb0c55`。该哈希识别本次所读文件，公开仓库地址识别项目谱系。[Paper-search 公开仓库](https://github.com/openags/paper-search-mcp)

【事实】ars-codex 的本机入口是 `academic-research-suite/SKILL.md`。`manifest.json` 记录适配版本 3.23.1，内置 ARS 上游锁定到 `4c5449017f46eb64d112a301d4817d22c7c9f3d9`，其中 Deep Research 为 2.12.1。入口按任务意图选工作流，再加载角色、参考规则和产物契约。本机入口的执行表规定普通候选发现走 Codex 浏览和权威来源。程序化引文存在性核验有独立入口与条件。安装、调用和工具选择是三个不同的可观测状态。[ARS-Codex 仓库](https://github.com/Imbad0202/academic-research-skills-codex) · [ARS 锁定提交](https://github.com/Imbad0202/academic-research-skills/commit/4c5449017f46eb64d112a301d4817d22c7c9f3d9)

| 证据类别 | 强度与适用范围 | 可核查位置 | 主要缺口 |
|---|---|---|---|
| 协议与提供方规范 | 高。在各自版本内界定传输、工具契约和 API 参数 | MCP Tools、生命周期、传输，各提供方文档 | 本机协商版本需要握手，索引、排序、风控阈值由提供方决定 |
| 本机源码与工具声明 | 高。可审计固定版本的执行分支和输入形状 | Paper-search 的 `server.py`、`paper.py`、`academic_platforms/`、`docs/` 与本机工具清单 | 工作目录中的真实授权状态、数据源可达性和索引快照需另证 |
| ARS 本机工作流与契约 | 高于泛化猜测。证明规范动作和产物边界 | `SKILL.md:269` 附近、`ars/deep-research/WORKFLOW.md:253`、该目录下 `agents/`、`references/` | 单次模型运行是否按规则选工具、如何给出学科标签，需操作轨迹证明 |
| 离线测试 | 高于类推。观察受控输入下的协议或函数输出 | 第 6 节的隔离调用和模拟数据 | 真实上游语料质量、故障率、阻断率与用户会话自动联动未测 |
| 工程惯例与提出的设计 | 假设或推断，用于可证伪的改造 | 第 4–7 节 | 需用固定语料、留出集与消融建立效果证据 |

【证据缺口】本机源码提交号未核实。未读取实际凭证、未获取线上论文结果或公开网页响应样本来测量连接器，也未看到用户历史会话中 Codex 调用该 MCP 的完整轨迹。**把 ARS 的研究规则和 Paper-search 的数据执行器串起来，是可以显式实现的组合。现有证据支持同一宿主拥有这两项能力，自动绑定仍待证。**

## 1. 调用链与职责归属

```mermaid
flowchart TD
  U["用户研究问题"] --> H["Codex 宿主"]
  A["ARS 路由与研究规则"] --> H
  H --> P["形成范围与查询计划"]
  P --> D{"宿主选择检索能力"}
  D -->|"ARS 默认候选发现"| B["Codex 浏览与权威来源"]
  D -->|"显式编排的 MCP 路径"| M["MCP Client 与本机 stdio Server"]
  M --> C["来源适配器与来源接口"]
  C --> R["解析、归一化与聚合"]
  R --> S["宿主核验、归类与缺口判断"]
  B --> S
  S --> O["带证据的文献清单或语料交接"]
  S -->|"有预算且有增量证据"| P
```

【事实】Paper-search 的聚合路径实现来源分派、并发、归一化和去重。ARS 的 Deep Research 将范围、候选发现、来源核验、综合分在不同阶段。显式研究筛选使用独立入口，适用时经确认的资格标准再做筛查。图中缺口回路是本文组合设计，触发条件写在第 6 节。

| 层 | 输入 | 处理与运行归属 | 输出 | 异常与代价 |
|---|---|---|---|---|
| 意图识别 | 原问题、指定语种和文献范围 | 【事实】ARS 按任务选模式，广泛论文选题有单独收敛路径。【假设】将确定约束与待确认关联编码到同一计划 | 研究问题、范围、直接与探索任务 | 误把推导概念当硬条件会漏检。高影响歧义保留多个解释或确认 |
| 工具选择 | 计划、可用工具和来源能力 | 【事实】宿主决定选择模型可用工具，ARS 提供研究规则。【推断】按日期、语种、类型能力表选源比默认 fan-out 可审计，判据是两种方案在等预算下的覆盖和成功率 | 核心来源、扩展来源、预期字段与预算 | 失去广撒网的偶然发现，使用独立探索分支补充 |
| 参数构造 | 规范概念、词块、日期与来源 | 【事实】聚合工具传同一 `query`，单源函数提供部分专用参数。【假设】以查询计划逐源渲染并验证转义和字段兼容性 | 实际工具名与参数记录 | 强约束无法下推时标为后置待核，语法无等价映射时标明损失 |
| 传输及鉴权 | 工具名与 JSON 参数 | 【事实】Codex Client 与本机子进程经 stdio 交换 JSON-RPC。连接器向上游单独发请求，授权随源而异 | 协议结果或错误 | 会话启动、工具参数、提供方凭证均可分别失败 |
| 获取 | 源特定查询与调用预算 | 【事实】来源适配器执行查询，聚合层围绕阻塞适配器使用有界线程池并等待各源 | 源响应或异常 | 线程等待超时与底层停止是不同事件。预算需分别覆盖等待和网络 |
| 清洗与合并 | XML、JSON、HTML 和来源字段 | 【事实】转换成 `Paper`，序列化后聚合；按单键保留先出现记录。【假设】归并记录时并存来源、版本、排名、字段冲突与缺失原因 | 带来源的候选集 | HTML 结构更改、缺摘要、伪同一条目。保留来源字段可回溯 |
| 语义判断 | 候选摘要、来源标签、资格要求 | 【事实】ARS 有摘要快速筛选与跨学科参考规则。【假设】显式分开学科、任务相关性、证据强度与访问层级 | 多标签、相关度、边界状态、证据片段 | 元数据不足时进入待核；高影响综述保留人工复核 |
| 结果组装 | 候选、核验与缺口账本 | 【事实】ARS 有搜索策略报告、证据矩阵与材料交接机制。【假设】通过来源标识、检索式、日期、排除理由生成证据包 | 审计记录、证据表、探索候选与缺口 | 某源失败时报告部分完成与停止原因，可单独重放 |

### MCP 与上下文的接口边界

【事实】对本机所采用的握手式协议，Client 先初始化及协商能力，随后以 `tools/list` 查工具名、描述、`inputSchema` 和可选的 `outputSchema`，以 `tools/call` 传名称和参数。工具结果可以有 `content`、`structuredContent` 和 `isError`。协议分页游标针对 `tools/list` 等列表操作。论文分页属于具体工具或上游 API，二者游标不可互换。MCP 官方还发布了 2026-07-28 版的无状态变更，复现所用请求格式应以目标端支持的版本为准。[MCP Tools 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) · [生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) · [分页](https://modelcontextprotocol.io/specification/2025-11-25/server/utilities/pagination) · [2026-07-28 变更记录](https://modelcontextprotocol.io/specification/2026-07-28/changelog)

【事实】本机这跳使用子进程标准输入与输出。远程 Streamable HTTP 若启用授权，有相应协议流程。两者都要与 Server→上游的 Key、机构权限、公共额度分开理解。宿主选择将工具描述供模型选择，并决定如何把返回值写入后续上下文。ARS 中加载的研究规则约束工作步骤，检索到的摘要、网页和 PDF 文本处于资料边界。上下文预算不足时，本文蓝图保留候选与证据在语料文件，向模型传带 ID 的片段。[MCP Transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [MCP Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) · [OpenAI Skills](https://developers.openai.com/plugins/concepts/skills)

## 2. 专题一 · 检索范围

下表的来源名是本机 `server.py:189–239` 中的聚合路由名。能力覆盖依据本机适配器及所链接文档。条目存在、可访问 PDF、可解析正文与同行评审情况分别记录。

| 来源组与本机路由 | 记录覆盖 | 时间与语种边界 | 摘要及全文可获得性 |
|---|---|---|---|
| 预印本与档案：`arxiv`、`biorxiv`、`medrxiv`、`iacr`、`ssrn` | 预印本和工作论文；arXiv 是多学科档案，IACR 偏密码学，SSRN 适配器以 OpenAlex 发现，生命科学预印本源采用各自服务 | arXiv 可用源语法表达范围；bioRxiv/medRxiv 适配器默认 30 天，查询语义与普通关键词不同；语种按所索引元数据 | 摘要与站点 PDF 随条目和提供方；论文版本与发表版本可同时存在 |
| 专科与全文档案：`pubmed`、`pmc`、`europepmc` | 生物医学引文与摘要、全文档案及欧洲聚合索引，三个集合有重叠 | 日期字段与语种筛选视数据库而异；PubMed 支持源端日期、语种和主题检索表达 | PubMed 条目常是引文/摘要，关联 PMC 号后还需检查可用的全文或授权；PMC 开放子集的再利用许可逐项判定 |
| 跨学科索引：`crossref`、`openalex`、`semantic` | DOI 登记元数据、跨学科作品与引文、学术图谱；可覆盖期刊、会议、预印本，部分含书章和数据等 | 数据按源投入范围和更新节奏变化。Crossref/OpenAlex 单源工具有 `filter`；Semantic Scholar 聚合入口才接通 `year` | 摘要、链接、引文和主题的完整性取决于源；DOI 与全文权限独立 |
| 学术网页与计算机索引：`google_scholar`、`dblp`、`citeseerx`、`acm`、`openreview` | Scholar 网页入口跨学科，DBLP 偏 CS 会议与期刊，OpenReview 公开投稿可能含未录用记录，ACM 适配器以 Crossref 做发现 | 取决于索引、条目与工具入口；未见统一语言合同 | Scholar 常只有可见片段，DBLP 以书目信息为主。公开投稿可有 PDF，公开可见与完成评审分别判断 |
| 仓储、OA 及发现服务：`core`、`openaire`、`doaj`、`base`、`zenodo`、`hal`、`unpaywall` | 聚合仓储、OA 期刊、机构档案；Zenodo/HAL 可出现数据、软件、报告等；本机 Unpaywall 是 DOI 查询，最多一条 | 日期、语言、资源类型按原库字段；Unpaywall 依赖已有 DOI | 可能提供落地页或 OA 位置。可下载性、版本、许可和机器解析各自核验 |
| 条件与机构：`ieee`、`wos`、`scopus` | IEEE Xplore、Web of Science、Scopus；`ieee` 根据 Key 是否存在加入聚合来源，WoS/Scopus 显式选择 | 索引范围和授权套餐决定可用参数和字段 | `read_scopus_paper` 支持请求全文分支，仍受接口和机构授权；其他源的发现记录同样不保证正文 |

【事实】代码的默认集合是 22 个基础路由加 ACM，IEEE 条件追加，WoS/Scopus 经显式选择。聚合工具文档字符串列的 22 项与运行时允许集合存在差异。来源代号只是可分派资格，例如将 Unpaywall 纳入关键词扇出会耗费编排空间而通常无结果。上游覆盖高度重叠，例如 SSRN→OpenAlex、ACM→Crossref。用新增唯一研究数度量各源价值，并记录共同的上游依赖。[arXiv API 手册](https://info.arxiv.org/help/api/user-manual.html) · [PubMed Help](https://pubmed.ncbi.nlm.nih.gov/help/) · [Crossref REST API](https://www.crossref.org/documentation/retrieve-metadata/rest-api/) · [OpenAlex 搜索](https://help.openalex.org/api/searching/) · [Semantic Scholar API](https://api.semanticscholar.org/api-docs/graphs) · [Unpaywall API](https://data.unpaywall.org/products/api)

【证据缺口】未测任何源当前最早覆盖年、各语种召回率、许可可用率及本机认证后的可用字段。ARS 有中文文献协议参考文件，Paper-search 当前聚合清单未列 CNKI、万方或维普。中文提问可通过中英文并行搜索增加机会；中文全文和本地期刊覆盖需要另行选用已授权的专门来源。时间计划要标明采用首次公开日、正式出版日还是索引更新时间，并将缺失年份保留为待核。

## 3. 专题二 · 数据获取、清洗与风控

### 3.1 真实请求构造与分页位置

| 本机路径 | 请求构造与解析 | 分页、截断与失败表面 |
|---|---|---|
| `academic_platforms/arxiv.py:177–239` | 【事实】普通多词输入被转成 `all:"…"`；带字段前缀、引号或布尔运算符的查询走保留语法路径。发送 `search_query`、`max_results`、`sortBy`、`sortOrder`，Atom 用 feedparser 解析，源标签进入 `categories` | API 本身支持 `start`，当前普通工具调用的参数构造未暴露 `start`。局部解析异常会漏掉单条，需比较原始条目数与有效条目数 |
| `academic_platforms/pubmed.py:16–100` | 【事实】E-utilities ESearch 以 `term`、`retmax`、`sort` 取得 PMID，再以逗号拼接的 ID 通过 EFetch 取 XML 书目和摘要，适配器给 `categories` 与 `keywords` 留空 | ESearch 当前调用用 `retmax` 控制数量；已有返回即进 EFetch。仅凭本机 `categories` 空值无法推定 PubMed 无 MeSH |
| `academic_platforms/crossref.py:40–165` | 【事实】`/works` JSON，`query`、`rows` 及可选 `filter/sort/order`，适配器将作品 `type` 放入 `categories` | 此搜索路径单次请求，`rows` 在本机被限制至 1000，工具层不暴露跨页游标。请求异常可被折叠成空列表 |
| `academic_platforms/openalex.py:49–218` | 【事实】`/works` JSON，入参为 `search`、`per_page` 和可选 `filter`。摘要由 `abstract_inverted_index` 的词位重建，`categories` 取最多五个 legacy `concepts` 名称 | 普通搜索只读首批，代码将 `per_page` 上限设为 100。该实现与官方可用的语义接口、Topics 字段分属不同路径 |
| `academic_platforms/semantic.py` | 【事实】Academic Graph `/graph/v1/paper/search`，请求指定字段，`fieldsOfStudy` 映射至 `categories`，支持 `year` | 本机路径按请求条数返回候选，聚合层不给调用方续页游标。API 的 relevance ranking 及索引延迟属于上游行为 |
| `academic_platforms/biorxiv.py`、`medrxiv.py`、`openreview.py` | 【事实】bioRxiv 支持 DOI、日期范围、类别或时间区间；medRxiv 将查询处理为近 30 天类别；OpenReview 从公开 notes 解析条目 | 前两者在适配器内部走日期分片和数字位置；OpenReview 有内部 offset 与上限。统一 MCP 响应依然只有当前批次 |
| `academic_platforms/ssrn.py:77–85`、`openalex.py:264+` | 【事实】SSRN 文献发现委托 OpenAlex SSRN 子查询，公共 PDF 获取走独立路径 | SSRN 子查询使用有扫描预算的 cursor；与普通 `search_openalex` 的一页行为不同 |
| `academic_platforms/google_scholar.py`、`dblp.py` | 【事实】Scholar 解析网页 HTML，处理某些限流、挑战和异常页面；DBLP 有官方搜索入口及 HTML 回退分支 | HTML 模板、延迟、访问政策均影响稳定性。合规蓝图仅启用获准 API、官方或授权数据入口 |

【事实】`server.py:578–705` 的 `search_papers(query, max_results_per_source=5, sources="all", year="")` 将同一字符串扇出，收集顺序由选源顺序决定，返回成功源记录、数量和错误。部分异常由适配器吞掉成为空数组，聚合无法区分真实零结果和被吞的失败。聚合的 `source_results` 是各分支返回行数，`raw_total` 是合并前行数，`total` 是去重后行数。全部来源无效的早退路径省略 `raw_total`。结果仍可能是 MCP 调用成功，因此宿主需要同时检查业务 `errors`。

【事实】`server.py:259–284` 的去重依次以小写去空白 DOI、标题与作者字符串、论文 ID 生成**单一键**，保留首条。对同题同作者的「有 DOI」和「无 DOI」记录，键分属不同分支；标识尚未对齐时会保留两条。预印本和发表版拥有不同 DOI 时也可能并存，直接按标题强合并又可能损失版次。此处没有跨源全局相关性重排或字段补全。调整来源顺序会影响保留记录和后续看到的摘要。

【事实】本机可选搜索缓存默认关闭，使用本地 SQLite，默认 TTL 24 小时，覆盖符合条件且经 `async_search` 的公共查询，缓存键含来源类、精确查询、结果上限、参数和配置指纹。仅缓存非空成功结果；机构源等受认证查询绕过公共缓存。同一时刻缓存未命中仍可能重复请求。聚合层默认每源等待上限 45 秒，Google Scholar 工具另有 20 秒预算，搜索线程池为 32 槽。各适配器的 HTTP 超时、重试和错误归类各自实现。外层取消期间，已运行的阻塞线程仍需等底层结束。线程上限表达资源保护；提供方配额需要独立的请求调度约束。定位见 `server.py:51–148、172–186` 和 `docs/SEARCH_CACHE.md`。

### 3.2 合规风控评估

下表等级衡量工程方案遇到阻断、违反访问约定或得出错误覆盖结论的风险。对特定站点的识别规则与账户状态保留【证据缺口】。

| 观察维度 | 官方 API 内的风险 | 自动访问网页的风险 | 合规动作 |
|---|---|---|---|
| UA / 客户端标识 | 低至中。缺公开要求的应用标识或联系信息会影响治理与排障 | 中至高。反自动化系统可能综合标识、协议和会话信号，单一 UA 不能解释 403 或挑战 | 满足官方客户端声明，优先稳定授权接口 |
| 请求频率与突发 | 中。多 Agent、多查询变体和重试会叠加而触发 429 | 高。连续翻页或并发取 PDF 会放大服务负荷 | 按提供方限速和配额排队，缓存、合并同一在途请求，尊重 `Retry-After`，在策略许可内有界指数退避 |
| 行为模式与验证码 | 中。重复探测、坏参数、未获权限请求会增加失败和成本 | 高。挑战、同意页和模板变更可能伪装成 200 或空结果 | 标记并停止该来源本轮；按已获授权的替代索引或人工许可流程处理 |
| robots、条款及许可 | 取决于 API 条款、订阅及用途。开放接口仍可能限制全文、保存或再分发 | 高。自动化是否获准须同时检查站点条款、robots 和许可 | 业务白名单、官方镜像或授权聚合接续，保留来源和权利说明；无授权时停在合法可用的记录层级 |

【事实】RFC 9309 定义爬虫需遵循的 robots 约定，访问授权属于另一机制。HTTP 429 表示请求过多，可能附 `Retry-After`。Google Scholar 帮助说明其不提供批量访问，并要求自动化遵循 robots。当前本机程序存在网页适配器，安装只证明代码路径存在。推荐的异常转换是 `200 + 有效记录 → ok`，明确空命中 → `empty`，临时错误 → `degraded`，挑战/权限 → `blocked`，达到预算或只完成部分页 → `partial`。429 待明确许可及剩余预算后有限重试，403 或验证码停止，网络超时与 5xx 记录失败来源和有限重试次数。[RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.html) · [RFC 6585 §4](https://www.rfc-editor.org/rfc/rfc6585.html#section-4) · [Google Scholar Search Help](https://scholar.google.com/intl/en/scholar/help.html)

【事实】本机全文相关入口分为读取已有标识、获取合法 PDF 候选、解析文件。仓储和 Unpaywall 可提供合法开放位置，引用前仍需核验来源和版次。源码中存在额外的版权敏感获取分支，蓝图只纳入授权来源。名为 `extract_sections` 的工具在声明中要求 POSIX 资源限制，按英文标题启发式识别本地 PDF 章节且无 OCR。本机 Windows 上即使可见该工具，也需要按执行条件判断；用现有的合法本地正文接口替代时，应保留页码、解析状态和截断标识。`read_*` 命名同样不足以保证全文，部分读接口返回摘要或元数据。定位见 `server.py:1166–1279、1343–1377` 和 `docs/PDF_SECTIONS.md`。


## 4. 专题三 · 摘要归类与隐含需求推导

### 4.1 判断来自哪里

【事实】Paper-search 的 `Paper.categories` 混装不同来源给出的信息，序列化为分号连接的字符串。arXiv 放入分类标签，Semantic Scholar 放入 `fieldsOfStudy`，OpenAlex 本机适配器放入旧版 `concepts`，Crossref 放入出版类型，Europe PMC 该字段放入期刊名，PubMed 适配器留空。索引原生标签、书目类型、载体字段和宿主生成的语义标签都要留出处。

【事实】OpenAlex 官方 Topics 是提供方依据标题、摘要和载体名生成的层次主题。当前 Paper-search 的 OpenAlex 普通搜索映射使用 `concepts` 字段。ARS 本机的 bibliography 指南要求用标题与摘要做第一轮相关性筛选、用正文做进一步核验，并记录日期、语种、来源等范围约束。Synthesis 和 interdisciplinary bridges 文件给出主题综合与跨学科关联方法，两者处于工作流指令和参考材料层。[OpenAlex Topics 官方说明](https://help.openalex.org/data/topics/)

【推断】如果宿主在相同 Paper-search 结果上加上细粒度小领域、方法或跨学科解释，最可能发生在宿主分析层或源字段映射层。支撑理由是聚合路径只分发、解析、合并，ARS 有对应文本指导。可验证方式是使用同一份原始工具 JSON 分别运行无 ARS 与有 ARS 的宿主处理，对照分类是否出现在原始记录中，并保存实际工具轨迹与说明片段。

【证据缺口】未观察到本机 ARS 对每条结果运行固定分类模型、向量库、统一置信度阈值或自动引用图扩展的完整运行轨迹。ARS 中提及的 S2 ID 去重和多索引交叉核验是工作流规范的一部分，执行须与入口条件和实际日志对应。OpenAlex 引用与被引工具在 Paper-search 中可用，单次运行是否调用须由轨迹证明。文中接下来的分数设计是可复现的改造方案。

### 4.2 复现分类策略

【假设】以“一级学科 → 二级主题 → 方法与任务标签”三个粒度做多标签分类。学科如计算机科学和运筹优化，主题如 Agent 工具编排与任务调度，方法标签如 DAG、依赖调度、执行反馈。文献是否回答研究问题另列，同行评审和证据强度分别判定。分类记录包括 `label`、`taxonomy_version`、`evidence_span`、`signals`、`score`、`decision`。字段均为拟议接口。

| 方法 | 适用输入与输出 | 长处 | 典型失效与处理 |
|---|---|---|---|
| 规则与词典 | 标题、摘要、来源标签 → 直接匹配与触发片段 | 离线可重放，足以构成 MVP | 缩写歧义、多义术语、跨语种和历史词汇变化。带上下文条件并按失效样本迭代 |
| 监督多标签分类 | 带人工金标的语料 → 多标签及可校准分数 | 标签体系稳定后可批量复现 | 少数类样本不足、跨域或无摘要。按语种和领域分别检验，允许弃权 |
| 向量相似度 | 文档向量与学科描述向量 → 最近学科或候选 | 能发现词面不同的概念 | 相近主题混淆、短摘要不稳、跨语言偏差。对不同模型单独校准，配合证据片段核验 |
| 主题建模 | 固定的候选集合 → 无监督主题簇 | 适合探索新方向与词簇 | 主题数、语料构成和随机种子会影响簇。适合找待命名主题，学科标签需再验证 |
| LLM 辅助判定 | 个别歧义条目的标题、摘要与分类准则 → 标签及证据片段 | 可解释多义与跨学科案例 | 依提示变化，可能生成无依据标签。校验片段确在原文，允许只给待核结论 |

【假设】可用确定性初始分数验证链路。每标签使用 `s = 0.50×摘要术语证据 + 0.30×标题证据 + 0.20×已映射源标签`，各项先取 0 或 1。初始 `s ≥ 0.80` 为高支持，`0.50 ≤ s < 0.80` 为待核，其余保留为探索或未知。它是支持分，不是概率。摘要缺失且无法核验核心方法时给待核，即使来源标签很强也不升级。以人工留出集重新校准阈值，分别报告接受覆盖、精确率与弃权后风险。部署上可用主题的父类别回退，避免用一个统一阈值强推所有细分类。若有多条证据支持多个标签，保留交叉归属。

### 4.3 从关联信号到可验证的隐含子问题

1. 【假设】先录入用户显式关注、禁止排除的文献类型和时间边界。将高影响歧义保留为两个子任务。以“找能把 LLMCompiler 的并发工具规划和 ReAct 的中途反思结合起来的论文”为例，显式目标是并行规划与观察后调整。可推导的子问题包括依赖图调度、部分失败后的重规划与评估指标。是否必须同时出现两个框架名称，由问题语义和用户范围决定。
2. 【假设】将扩展理由绑定到证据。共现可以提议“DAG/execution feedback”，它只反映语料关联。引文前后向扩展能发现改名和较早工作，也受老论文积累优势及索引覆盖限制。主题向量可发现“adaptive task scheduling”等邻域，通常需确认仍面向工具调用。方法迁移可探索“dynamic DAG repair”一类术语，先比对依赖约束、在线性和评估目标，证据弱时留在探索集。
3. 【假设】为每条推导存 `origin`、`seed_ids`、`relation_type`、`supporting_span_or_edge`、`query_variant`、`scope_status`。新子问题仅在有证据、在预算内并产生去重后增量时扩展。上下游语义相似、引用关系、能否复现有效方法三者分别验证。最终报告区分直接证据、组成机制和跨域类比。

## 5. 专题四 · 关键词定位与漏检补偿

【事实】关键词定位可发生在宿主的术语拆分和布尔构造、连接器对字符串的改写、以及上游索引的检索与排序三处。本机聚合不做词块语义编译。arXiv 适配器对普通多词输入加短语引号，PubMed 端可执行 Automatic Term Mapping（具体引号、字段标记和限制影响实际解析），Crossref 走书目查询，OpenAlex 普通路径走关键词 `search`。Semantic Scholar 是服务名称，不能从名称推定本机提供通用向量召回。[arXiv API 手册](https://info.arxiv.org/help/api/user-manual.html) · [PubMed Help](https://pubmed.ncbi.nlm.nih.gov/help/) · [OpenAlex 搜索](https://help.openalex.org/api/searching/) · [OpenAlex 语义搜索](https://help.openalex.org/api/semantic-search/)

| 漏检位置 | 成因与定位证据 | 补偿方案及代价 |
|---|---|---|
| 查询构造 | `LLMCompiler` 与 `LLM Compiler`、缩写和全称、语种翻译、多义词、术语随年代漂移。比较规范概念和每次实际发送字符串 | 为主概念建 `alias` 表，标别名来源、语种、有效年代与消歧条件。中文和英文保持并行检索，回译只检查含义偏移。新增变体增加请求与误召回 |
| 匹配 | 短语引号约束、中文分词、词形、连字符、布尔分组、`NOT` 误排、字段不支持和目标词只在正文。用可命中的已知论文和逐源诊断定位 | 先将词块表示为 OR 同义词组，再按各源语法组合，另跑松约束和人工精选种子。保留原始词面与来源查询，避免一个平台的语法传播到其他源 |
| 排序截断 | 结果在首批之后，来源排序混用，聚合按源拼接后再被宿主上下文截断。记录来源内 rank 与取得深度，固定查询提高深度做对照 | 原生分页可用且获准时分别保存游标与页界。合并前去重，按来源内排名做 RRF 或重排，监控延迟、末端新增率与上下文耗费 |
| 归一化与去重 | DOI 变体、无 DOI、作者顺序或跨语种标题差异导致疑似匹配。首条缺摘要会影响后置判定 | DOI 规范化与命名空间 ID 优先，保留预印本和发表版关系，题名相似仅生成候选关系。对人工对照对评估误合并和误拆分 |
| 后置过滤 | 年份含义不一致，空 language/abstract 被拒，出版类型标签误作学科，把预印本一律丢弃或硬绑定框架名 | 三态 `include/review/exclude`，逐条保留理由，区分“上游已筛”与“本地待核”，比较过滤前后的已知文献存活率 |
| 语料从未覆盖或源失败 | 索引未收录、付费墙或语种偏差、限流被折叠为空。在已获许可的来源用已知标识与来源状态对照 | 选择互补授权索引或使用既有许可数据快照。记录共同上游、缺口和有效来源数，避免把故障计成无文献 |

【假设】在没有可比来源分数时，用倒数排名融合（RRF）在合并后的研究簇上计算：

```text
score(d) = sum(1 / (k + rank_j(d)) for each ranked list j containing d)
```

`rank_j` 从 1 开始，`k` 由留出集选择，初始比较 `k=10` 和 `k=60`。同一上游可先在家族内合并，避免 SSRN 和 OpenAlex 因共用索引重复加权。RRF 适合跨源排序不等标的情况，会削弱绝对相似度信息并受截断影响。单旗标来源和独立词面变体都须保留 provenance，融合后可回放排名来源。高成本替代为候选重排模型，输入预算和域偏差需专门评估。[RRF 原始论文](https://cormack.uwaterloo.ca/cormack/cormacksigir09-rrf.pdf)

## 6. 可复现蓝图

### 6.1 模块接口与最小执行路径

下列名称属于【假设】复现设计，Paper-search 的已观测工具契约见本节后半部分。实现只需本地 JSONL 和一个进程，随后可切换受支持的 MCP 执行器。

| 模块 | 最小输入 → 输出 | 失败时输出 |
|---|---|---|
| 研究范围与计划 | `Plan` 保存原问、概念组、硬约束与推导子问题、查询版本、最大总请求数和截止时间 → 有序 `QueryTask` 列表 | `scope_review`，含冲突项与能独立执行的任务 |
| 来源能力表及查询编译 | 任务 + 词块、`supports_filter`、排序和分页特性、合法访问入口 → `tool_name`、`arguments`、语义损失、后置核验字段 | `unsupported`，范围变更需显式记录 |
| 检索执行 | 离线夹具或显式 MCP → `SourceRun`，含状态、计时、源查询、cursor、条目、错误、预算和停止原因 | `empty/degraded/blocked/partial` 等可区分状态 |
| 归一化与实体解析 | 原行、源类型和原始 ID → 研究簇 ID、版本 ID、全来源、原始/规范字段、许可与全文状态 | `unresolved` 或 `conflict`，保留证据 |
| 融合与分类 | 带 rank 的来源序列与候选簇 → 全局排序、证据锚点、标签与待核原因 | 源不可用时使用现有候选；缺字段时给相应弃权 |
| 证据交接 | 直接/组成/探索候选、核验状态、检索记录 → 搜索策略报告、文献矩阵及可映射的 ARS 交接材料 | 能标明缺口、审计入口和哪些记录只有摘要 |

MVP 操作顺序为 **固定研究范围 → 逐源渲染 → 读取夹具 → 保留每源状态与原始排名 → 去重及版本关联 → 三态判断 → 缺口回路 → 生成证据包**。首轮只存结构化元数据，全文通过有许可的本地资料单独补齐。简单分析可由宿主直接汇总，采用 ARS 语料工作流时依所选模式映射到既有材料契约，保留来源与实际阅读范围。试验先用 `paper_search_mcp.server` 的本地声明和测试夹具核对接入，开放网页分支不参与 MVP。

下面以“2023 年起、允许中英文，寻找并行工具计划与观察后重规划”为例。三条查找任务是【假设】可复现方案，参数名来自已测声明。先将时间字段定义为首次公开日，再记录各源能提供的日期语义。源日期意义不完全对齐时扩大召回范围，并用统一证据规则复核。

| 分支 | 逐源参数方案 | 纳入判断 |
|---|---|---|
| 明确框架种子 | 对 arXiv 使用 `all:LLMCompiler OR all:"LLM Compiler"` 与 `all:ReAct` 两个独立查询，留存各自命中 | 直接映射到各框架的证据；过宽的 ReAct 匹配需人工或规则消歧 |
| 方法交集 | 对 OpenAlex 分别发送 `parallel tool scheduling`、`observation driven replanning`，使用单源 `filter="from_publication_date:2023-01-01"` 作为来源端初筛 | 同一研究同时支持并行/依赖执行与重规划时标为直接；仅支持一个方面时标为组成机制 |
| 中文与邻域 | 分别查询“并行工具调度”“执行反馈 重规划”，保留自有中文语料的匹配结果。若引用图可用，围绕已核验种子做一次有界跟踪 | 中文标题先用原词核验；在非 Agent 场景的方法类比进探索集 |

【推断】适配器以源原生语法保留能力，聚合入口以统一签名降低宿主编排成本。支撑理由是单源签名比聚合入口有更多筛选参数。可用相同夹具固定总预算、随机交换来源顺序并比较结果的语义范围、重复率和已知召回，检验两阶段编排是否有效。

| 设计选择 | 选择理由与适用边界 | 替代方案及代价 |
|---|---|---|
| ARS 驱动计划，MCP 作为可换的检索执行器 | 两套源码和权限独立，替换源或宿主时保留研究范围与决策 | 全部编进一个 MCP 可统一调用，但将研究规则绑定部署，改动和复用成本更高 |
| 聚合首轮侦察，专用工具处理重要约束 | 首轮扇出省编排，单源查询能信息无损地保留日期与语种字段 | 一律逐源渲染控制更强，每个适配器的兼容测试和工具维护更多 |
| 保留 `work` 与 `version`，按字段来源合并 | 同一研究的多个版本可被召回和核验，减少重复计数 | 一行一 DOI 最容易实现，跨版本统计和缺摘要补全更弱 |
| 规则起步、低证据弃权 | 调试可解释，少量术语和语料足够。目标域扩大时再校准模型 | 上来训练或采购分类器可扩大覆盖，但需要标签、维护、漂移检测与标注成本 |
| 有预算的检索循环与独立探索集 | 自动补召回仍受用户原始范围、来源许可与执行预算限制 | 开放式图遍历可挖远邻，但会放大主题漂移、引文偏置和资源消耗 |


### 6.2 本机离线实测与返回契约

【事实】在独立测试进程中以本机 `0.1.4` 源码运行 stdio，空配置隔离实际凭证与缓存；禁止对外连接。Windows 受限环境中的测试探针以定时唤醒替换 asyncio 的内部 loopback 唤醒方式，业务代码和 JSON-RPC 消息序列保持原样。握手返回 `protocolVersion=2025-11-25`、`serverInfo.name=paper_search_server`、`serverInfo.version=1.27.2`。后者是服务暴露的 SDK 版本号，Python 包版本另为 0.1.4。无额外授权的隔离进程列出 **71 项工具**，这一批无 `nextCursor`。这不代表有 71 个文献来源。

| 实测工具 | 参数与默认值 | `outputSchema.properties.result` |
|---|---|---|
| `search_papers` | `query` 必填，`max_results_per_source=5`，`sources="all"`，`year=""` | object |
| `search_arxiv` | `query` 必填，`max_results=10`，`sort_by="relevance"`，`sort_order="descending"` | array |
| `search_pubmed` | `query` 必填，`max_results=10`，`sort="relevance"` | array |
| `search_crossref` | `query` 必填，`max_results=10`，`filter=""`，`sort=""`，`order=""` | array |
| `search_openalex` | `query` 必填，`max_results=10`，`filter=""` | array |
| `search_semantic` | `query` 必填，`year=""`，`max_results=10` | array |
| `get_citing_papers`、`get_referenced_papers` | `identifier` 必填，`max_results=10`，`filter=""`，`max_pages=5`，`max_requests=8`，`timeout_seconds=30` | object |

离线复验可在本机同版本环境运行仓库 `tests/test_mcp_stdio.py`，或通过标准输入依次发送以下消息。每个有 ID 的请求应等响应再继续，`notifications/initialized` 无响应。运行于测试工作目录，并将 `PAPER_SEARCH_MCP_ENV_FILE` 指向单独的空配置，禁用缓存。两个异常用例在源适配器之前返回。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"offline-probe","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_papers","arguments":{"query":"fixture","sources":"not-a-source"}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"search_papers","arguments":{}}}
```

【事实】ID 3 的 JSON-RPC 业务对象位于 `result.structuredContent.result`，同一对象在 `result.content[0].text` 中有 JSON 文本表示。其 `sources_used=[]`、`papers=[]`、`total=0`，`errors` 同时说明未知来源和无有效来源。该调用未置 `isError=true`。ID 4 缺少 `query`，观察到 `result.isError=true`。这提供了三个解析层次：JSON-RPC 错误、MCP 工具错误、业务对象内的分源错误。字段消费应按工具声明解包。

【事实】函数级离线测试替换四个源函数，并让 `search_papers` 使用真实聚合和去重。arXiv 返回一条带 DOI 但缺摘要的记录 `a1`，以及同标题作者无 DOI 的 `a2`。Semantic Scholar 返回同 DOI 的 `b1`，含摘要且 DOI 字母大小写不同。Crossref 模拟抛出超时，OpenAlex 模拟成功返回空列表。

| 验证项 | 实际观测 |
|---|---|
| 分源和降级 | `source_results = {arxiv: 2, semantic: 1, crossref: 0, openalex: 0}`。只有 Crossref 在 `errors` 中。该超时由桩注入，未测量真实网络等待 |
| 合并和去重 | `raw_total=3`、`total=2`。先选 arXiv 时结果为 `a1,a2`，保留 `a1` 的空摘要。同题同作者但无 DOI 的 `a2` 仍在 |
| 调整顺序 | 改为 Semantic Scholar 在先，首条变为带摘要的 `b1` |
| 日期传播 | arXiv 收到 `('fixture', 5)`，Semantic Scholar 收到 `('fixture', year='2024', max_results=5)` |
| 复验方式 | 用 `unittest.mock.AsyncMock` 替换 `server.search_arxiv` 等四个函数，在本地调用 `await server.search_papers('fixture', 5, 'arxiv,semantic,crossref,openalex', '2024')`，再交换两源顺序验证 |

【证据缺口】上述是受控的本地程序观测，未覆盖 Codex 产品界面的自动工具选择、用户实际源凭证、提供方响应、索引覆盖率或语义分类模型的准确率。后面的评测方法提供可独立执行的验证路径。

### 6.3 人工标注夹具与漏检可复现对照

固定合成记录和预期等级。用完全相同的语料、范围和 `K` 对照原式和扩展式，外部端点由本地桩替换。

| Fixture ID | 内容和元数据摘要 | 金标及用处 |
|---|---|---|
| F01 | 标题仅有 `LLM Compiler`，摘要有 parallel tool calls，2024 | 组成机制。验证拼写变体和空格 |
| F02 | 标题仅有 `ReAct`，摘要有 `observation-driven replanning`，2024 | 组成机制。验证独立反馈术语 |
| F03 | 标题为“依赖图上的并行工具调度与在线重规划”，2024 | 直接相关。验证中英文并行与语义覆盖 |
| F04 | 标题“Reactive compilation for circuit design”，2024 | 无关。验证多义消歧与硬排词的风险 |
| F05 | 与 F03 同 DOI、标题译名、只有英文摘要，来源不同 | 同一研究。验证 DOI 归并与多来源摘要留存 |
| F06 | 标题命中，摘要及年份缺失，ID 不完整 | 待核。验证未知字段三态 |
| F07 | 与 F03 高相似，日期 2022。例子设硬范围为 2023 年起 | 规则排除。验证聚合 `year` 未跨源生效时，后置筛选可接住 |

将 F03 在源夹具中置为第 6，首轮取 5 时无法进入候选，续页或改写才能恢复。把 F03 设为缺 DOI、F05 保留 DOI，比较现有与提案去重是否能提出同簇待核。让一个源显式抛超时、另一源正常返回 0 条、第三源解析成功，确认三者可分辨，并且成功源仍进入报告。将语种或出版日期隐藏，检查是否从待核升级过快。任何夹具通过只证明路径和规则，真实召回率还要另做独立标注。

| 关键推断或缺口 | 低成本验证 | 通过判据 |
|---|---|---|
| 真实 Codex 会话是否把 ARS 直接接到此 MCP | 在可控工作区向宿主提供相同的离线桥接工具，分别声明使用或不指定 MCP；保存工具名、入参、顺序和选择理由 | 只有实际 `tools/call` 轨迹能证明该轮走过 MCP；默认路径由多轮重复轨迹支撑 |
| 聚合层有无统一年份与全局重排 | 模拟两个来源记录入参和控制返回顺序，交换来源列表并重复 | 若 `year` 只进 S2 且显示顺序随来源变化，可证伪“统一年份／全局排序” |
| 摘要标签在哪一层生成 | 同一夹具分别查看提供方原始字段、MCP 序列化与宿主产物 | 相同标签在最初可见处有证据，后生成的标签可追溯到规则与原文 |
| 语义扩展及引用补偿是否值得 | 让等预算基线和扩展方法访问相同固定语料，引用图也使用夹具 | 比较每次新增的独立相关研究、误召回和请求成本；固定截止条件 |
| 403、429、200 挑战与真空结果是否分离 | 用保留响应体和状态码的合成夹具触发各分支 | 状态可被审计；受阻源停止，限流处理在允许的预算内 |

### 6.4 质量口径与停止条件

- `Recall@K = 前 K 个唯一研究中的相关数 / 金标相关研究总数`。`Precision@K = 前 K 个唯一研究中的相关数 / K`，同时报告实际返回不足 K 的次数。金标固定在可审计语料，开放世界场景用多源池化及独立种子作为近似分母，并标注范围。缺少可用金标时将结果记为未测。
- 分类用多标签 Macro-F1、交叉学科子集召回、弃权率与接受标签精确率。以所需证据覆盖来区分“学科预测成立”和“本文可据此支持结论”。来源覆盖可定义为经人工核验有证据的预定子领域数 ÷ 预定子领域数，另报每个来源新增唯一相关研究数。
- 可靠性用 `ok 或明确 empty 的来源请求 / 实际发起来源请求`，外加 `blocked / degraded / partial` 各自占比、P95 延迟、配额和单位新增相关研究成本。复用缓存时分开报告冷、热两种。以研究簇计数，同时报告去重前后数量及误合并率。
- 由调用预算、截止时间、合法来源可达性、连续两轮无新增独立相关研究的条件控制停止。两轮是 MVP 的初始值。候选越多不等于覆盖越好，报告停在哪个条件并指出未完成的来源、语种或时间区间。

## 7. 分级改良清单

【假设】这份优先级以“个人或小团队可重放”为目标。收益待建基线验证。高成本项目在廉价对照出现明确瓶颈后进入。

| 问题点 | 改良方案 | 预期收益 | 实现成本 | 验证指标 |
|---|---|---|---|---|
| 同一 query 扇出，日期及检索语法不一致 | 加来源能力清单、逐源编译与后置三态核验；日期区分首次公开和正式出版 | 漏检与误纳可归因、约束更可靠 | 低，少数核心源先落地 | 已知条目召回、越界率、语法失败率 |
| 失败被吞为空、聚合只能知道取得行数 | 增加类型化状态、页界与截断原因、来源失败回放 | 真实零结果可辨，部分完成可解释 | 低至中，优先改高使用率连接器 | 状态分类准确率、请求成功率、部分完成率 |
| 首条保留造成字段丢失、存在不同上游别名 | 记录 provenance 和原始 rank，用规范 ID 与版本关系合并。在源家族内去重后应用 RRF | 更完整的摘要和排名、降低重复计数 | 低至中 | 重复率、误合并率、Recall@K、nDCG@K |
| 别名、跨语言和术语漂移 | 加领域同义词、缩写与历史术语表，中英分别编译并保留回译审计 | 改善无词面重合的覆盖 | 低至中，字典随领域增加 | 分语种 Recall@K、每路新增相关率、误召回率 |
| 冷启默认扇出及重复未命中增加频率 | 默认少量互补来源，启用适用公共缓存，在途请求合并、按源限速、配额内退避 | 降低无效重复、尾延迟和限流 | 低至中 | 缓存命中、每次运行上游请求量、429 比例、P95 |
| 只按查询词和来源排序会遗漏交叉领域 | 加许可语料上的稀疏与语义双路、受预算的引文扩展与精排 | 提升改名及跨学科文献召回 | 高，需要索引、样本、维护及额外计算 | Recall@K、nDCG@K、每查询新增相关率、P95 |
| 学科标签来源混杂、摘要不足与错分 | 建版本化分类图、分域校准、多标签评测与人工复核队列 | 可解释分层归类及可控弃权 | 高，需要标注与回放基础设施 | Macro-F1、跨领域召回、弃权覆盖、已接受标签精确率 |
| 缺少全文访问与版次证据 | 对接合法 OA 或馆藏入口，显式记录访问、许可、版次、页码、OCR 和解析状态 | 读者能复查证据位置和实际证据层级 | 高，取决于授权与 PDF 工具链 | 合法全文成功率、正确版次率、段落定位准确率 |

### 源码定位索引

| 要复查的问题 | 本机定位 |
|---|---|
| 工具签名与路由、等待预算、返回、去重 | Paper-search `paper_search_mcp/server.py:48–186、189–284、577–705` |
| 归类字段的来源与类型 | Paper-search `paper_search_mcp/paper.py:9–74` 及 `academic_platforms/{arxiv,pubmed,crossref,openalex,semantic,europepmc}.py` |
| 本机分页案例 | Paper-search `academic_platforms/{openalex,openalex_relations,biorxiv,medrxiv,openreview}.py` |
| 局部结果、缓存安全与全文边界 | Paper-search `docs/{SEARCH_CACHE,PDF_SECTIONS,OPENALEX_RELATIONSHIPS,INSTITUTIONAL_CONNECTORS}.md` |
| ARS 发现、核验与综合的责任 | ARS-Codex `SKILL.md:269–279`，`ars/deep-research/WORKFLOW.md:253–311`，`agents/{bibliography_agent,research_architect_agent,synthesis_agent}.md` |
| ARS 范围和跨学科规则 | ARS-Codex `ars/deep-research/references/{interdisciplinary_bridges,chinese_literature_api_protocol}.md` |
