# 材料客户发掘 Agent 运行说明

`mca_harness/` 是 Agent 的 Python 执行包。`ResearchRunner` 是研究流程的入口，它按机会组织检索、读取原件、核验事实、检查缺口和保存评分。大模型可参与规划下一步动作及从原件提取候选事实。工具调用、证据接纳、窗口更新、评分和报告发布由宿主程序执行。 [运行器](runtime/runner.py#L137) · [ReAct 规划器](runtime/react.py#L80)

规则文件和回放数据分别见 [`config/README.md`](../config/README.md) 和 [`fixtures/README.md`](../fixtures/README.md)。每个批次的配置快照、证据账本、正文和报告默认保存在 `runs/<run_id>/`。

## 1. 入口与主流程

`python -m mca_harness` 通过 [`__main__.py`](__main__.py) 进入 [`cli.py`](cli.py)，安装后的 `mca` 命令也调用同一个入口。项目的 [`Run-Agent.ps1`](../Run-Agent.ps1) 先导入对象，再以 `--live` 启动研究。

```text
ingest → app.create_run
         加载规则 → 归一化名单 → 建立对象和初始机会 → 写入批次账本

run    → app.run_batch → ResearchRunner
         按机会调度 → 规划 → 执行工具 → 读原件 → 核验 → 检查缺口
                      ↑                                  │
                      └──────── 在预算内继续补查 ─────────┘
         停止后保存评分、分档和补证队列 → 批次排序 → 冻结快照

report → app.generate_reports
         校验规则、评分和证据摘要 → 生成 Markdown、表格和运行日志
```

- **`ingest`** 调用 `app.create_run()`，为新批次创建账本并保存导入回执。
- **`run`** 调用 `app.run_batch()`，打开指定批次，装配连接器、规划器、预算和取消信号，再由 Runner 执行。命令行默认在研究后自动生成报告，`--no-report` 可跳过这一步。
- **`report`** 根据已有批次快照重新渲染。直接在 Python 中调用 `app.run_batch()` 会返回研究结果和快照，生成报告有独立的 `app.generate_reports()` 调用。

入口代码见 [命令分派](cli.py#L174)、[批次创建](app.py#L215)、[运行装配](app.py#L428) 和 [报告入口](app.py#L668)。

## 2. 主要数据结构与账本关系

[`domain.py`](domain.py) 定义数据结构、状态枚举、原因码以及任务和证据的字段校验。下面这些记录是读代码和排查运行结果时的入口。

| 记录 | 保存的内容 |
| --- | --- |
| `Run` | 批次 ID、输入摘要、截止日、适用轨道、预算、规则版本与配置摘要。 |
| `Entity` | 名单中的学者或企业，包括规范姓名、单位、别名、方向、身份状态等。 |
| `Opportunity` | 围绕一个对象待研究的具体任务，记录执行单元、采购人、项目编号、父机会、窗口和研究状态。评分和分档绑定到机会。 |
| `ActionProposal` | 规划器建议的动作，包含卡号、工具、查询或待阅读对象，以及停止或复核原因。 |
| `QueryTask` | 经宿主登记的工具任务，包含作用机会、卡号、来源、查询参数、版本、依赖和幂等键。 |
| `ToolObservation` | 工具实际返回的结果，包含命中、空结果、受限、错误、逐源状态、请求计数和相关文档。 |
| `DocumentVersion` | 可回查的文档版本，包含 URL、发布方、发布日期、来源家族、读取层级和内容指纹。 |
| `ClaimProposal`、`Claim` | 前者是待核主张。后者记录核验结论，关联文档、引文位置、判断键、适用单元、支持性质和原因码。 |
| `OpportunityScore`、`Gap`、`Snapshot` | 分别保存单机会评分、补证事项，以及供报告发布使用的批次冻结结果。 |

一条报告结论可以沿 `Claim → DocumentVersion → 正文与引文位置` 回查其证据，也可以沿 `ToolObservation → QueryTask → 检索卡与来源` 回查取得证据的过程。`documents` 记录版本，`document_origins` 记录文档来源，`document_texts` 记录本地正文路径和哈希。 [记录定义](domain.py#L594) · [SQLite 表结构](store.py#L42)

## 3. 导入名单与冻结配置

1. `app.create_run()` 加载 [`config/manifest.json`](../config/manifest.json) 指定的规则，校验配置间的引用并计算 `config_digest`。随后创建 `ledger.sqlite`，把该批次所用的规则复制到 `config_snapshot/`。
2. `ingest.py` 识别 Excel、CSV 和粘贴文本中的轨道及表头，归一化姓名、单位和企业名，处理重复、缺字段、同名待澄清及不支持的行。导入回执记录有效行、重复行、待澄清行和抽样结果。
3. 合并各输入后统一应用批次抽样。当前默认超过 100 个对象时首查 20 个，并预留低公开度名额。有效对象保留在 `entities` 中，进入首查计划的对象才生成待执行的初始机会。
4. `run`、续跑和 `report` 重开已有批次时，优先读取它自己的配置快照并校验摘要。修改项目根目录的规则后，用新建批次运行相应口径。

初始机会通常记录已知执行单元，其实验环节、项目和采购窗口待定位。在线研究中，符合对应来源和归属条件的执行基地、专项预算项目及具体采购标包可以形成子机会。子机会带父机会、来源原件、采购人或项目编号，并可进入同批调度。 [导入流程](ingest.py#L1129) · [初始机会](ingest.py#L1016) · [规则快照](app.py#L383) · [子机会发现](runtime/runner.py#L1286)

## 4. `runtime/` 如何推进研究

### 外层调度和机会内循环

`ResearchRunner.run_batch()` 管整个批次。它读取待处理机会，逐一执行，并在满足条件时追加新发现的产业子机会。普通研究机会进入 `run_opportunity()` 的轮次循环，采购标包和专项预算项目有专门的追证路径。单个机会异常后，批次会记录错误、保留该机会已落账的内容并继续处理其他机会。 [批次调度](runtime/runner.py#L194) · [单机会入口](runtime/runner.py#L428)

`ResearchRunner._round()` 管一轮研究，从当前账本和预算构造规划上下文，执行经过检查的动作，读取值得追证的原件，提交并核验事实，再更新窗口、计算暂定评分、生成缺口并决定是否开始下一轮。这是阅读运行流程最直接的入口。 [一轮研究](runtime/runner.py#L716)

### 学术轨的三步业务判断

学术和产业共用一套推进关系。主体、执行单元与机会能绑定时，既有材料任务待补也可以核验建设意愿。正式意愿和当前建设范围核定前，可以预研流程、瓶颈和接口。需求结论与一期试点仍须在已核建设范围内，有同一执行单元的实际瓶颈、集成和合规证据。

| 步骤 | 放行依据 |
| --- | --- |
| **① 查学者关联信息** | 身份资格已通过，同一机会的材料实物实验或平台任务能用原件归属到执行单元。待消歧或待核任务进入补证。 |
| **② 判断自主实验室建设意愿** | 同一机会的原件支持具体建设、改造、试点或采购动作，能核到标的范围及当前窗口。窗口关闭、明确取消或禁联时结束该机会。 |
| **③ 判断自主实验室需求** | 在第二步核实的范围内，核对课题组实际瓶颈、集成与合规证据，再形成一期需求。单机标的可能支持单环节试点，实验岛与闭环仍需各自的依据。 |

三个状态、证据 ID 和可放行的试点边界随机会评分冻结。综合报告和学术分轨报告显示当前步及补证原因，候选表也以同一结论控制试点建议。新配置只应用于加载该规则版本的批次，已冻结批次仍根据自己的规则快照出报告。 [学术三步判定](decision/academic.py) · [试点边界](decision/pilot.py) · [分档](decision/tiers.py#L143)

### 产业轨的三步业务判断

产业轨可并行检索企业公告、财报、基地资料、专利实施例、采购文件和运行记录。法人、基地与具体项目的归属经核实时，可以用同一单元的正式公告独立核验建设意愿，同时补查既有材料任务。

| 步骤 | 放行依据与补证方式 |
| --- | --- |
| **① 查询产业界信息** | 用主体和基地资料核对法人全称、实际执行基地或研发、质控部门。用任务文件、实验记录或定向采购原件确认该单元承担材料配方研发、中试验证或批次质控。为优先名单另核最近完整财年的营收、币种与披露口径。 |
| **② 判断自主实验室建设意愿** | 核对同一执行单元的建设、改造、试点或采购原件，确定实验室标的和当前窗口。采购证据核对买方和编号，招标中的机会要求有明确的未来截止日。取消、禁联与窗口终结会停止推进该机会。研发投入、招聘、智能工厂和一般产线扩建可用于发现线索。 |
| **③ 判断自主实验室需求** | 在第二步核实的建设范围内，对照实际受阻的配方制样、样品交接、仪器检测、批次放行或报告处理环节。以客户侧接口、设备和合规依据确定一期试点范围。实验岛需要核多模块、状态查询和物理交接能力，闭环还需既有稳定实验岛、可追溯数据和人审、停止规则。 |

集团、基地、专项项目及每个采购标包保留各自的证据和窗口。缺口队列在预算内推进主体和任务核对、意愿补证及需求预研。产业分轨报告与综合报告展示三步状态和证据，候选表仅在第三步通过时生成一期方案。 [产业三步判定](decision/industry.py) · [意愿与需求判断](decision/workflow.py) · [补证队列](evidence/gap.py)

### 上下文与规划器

[`context.py`](runtime/context.py) 汇集对象、执行单元、已核事实、历史观察、未解决缺口和剩余预算。首轮选卡参考手册的 `first_round`，后续优先考虑缺口建议卡，再纳入预留卡和定向补查卡。当前卡预算参数为 6，预留 2 张给补查，普通机会首轮规划上下文的候选卡上限为 4。宿主可以补齐模型遗漏的可用首轮卡，最终受当轮预算约束。 [`context_budget.py`](runtime/context_budget.py) 控制文档数量、正文字数和观察历史，并保留文档 ID、事实 ID 和必要的引文定位。 [首轮候选限制](runtime/context.py#L92) · [首轮计划合并](runtime/runner.py#L570)

| 规划器 | 职责和使用方式 |
| --- | --- |
| [`HeuristicPlanner`](runtime/planner.py#L130) | 根据手册、卡模板和缺口生成动作，通过离线标注或规则读者提出候选事实。`--no-react` 且未指定 `--llm` 时使用。 |
| [`ReActPlanner`](runtime/react.py#L80) | 根据当前状态和观察向模型请求结构化动作或候选事实。当前规则默认启用，有可用模型配置时采用。动作结构不合格时按配置尝试修复，随后可回退到启发式。 |
| [`LlmPlanner`](runtime/planner.py#L599) | 提供模型规划、阅读和模型请求的基础实现。`--no-react --llm` 选择普通模型规划路径。 |

`--live` 决定检索与读原件的通道，`--react`、`--no-react` 和 `--llm` 决定规划器。默认配置启用 ReAct 时，如果模型配置缺失，宿主记录 `agent_fallback` 并改用启发式。显式要求模型但配置不足时，程序报告配置错误。离线回放可与模型规划配合使用。 [运行模式接线](app.py#L428)

### 动作控制和恢复

[`policy.py`](runtime/policy.py) 检查研究轨道、可用卡、工具、来源、域名和预算。[`query_guard.py`](runtime/query_guard.py) 负责清理无效查询。Runner 为通过检查的动作生成带查询版本和幂等键的 `QueryTask`。对有条件重试的任务，[`retry_policy.py`](runtime/retry_policy.py) 区分原样重试、换查询或来源、停止等状态。[`stop_rules.py`](runtime/stop_rules.py) 判断本轮是否产生进展，新增去重候选线索和新增已核事实均可计入进展。 [动作校验](runtime/policy.py#L100) · [构建任务](runtime/runner.py#L2536)

普通机会当前默认最多首轮加两轮定向补查，每机会请求预算 60 次、模型调用预算 12 次。循环还处理连续无进展、重复来源、访问受限、窗口终结、时间限制和取消。`--resume` 从检查点恢复轮次，尝试继续处理已落账但尚未完成阅读的观察，按规则重置可重试任务。已有冻结评分的机会可直接跳过研究。 [单机会循环](runtime/runner.py#L428) · [模型预算](runtime/runner.py#L624) · [观察恢复](runtime/runner.py#L655)

[`async_runtime.py`](runtime/async_runtime.py) 提供后台异步执行、超时和取消控制，[`llm_stream.py`](runtime/llm_stream.py) 解析流式模型返回并提供进度，[`llm_probe.py`](runtime/llm_probe.py) 支持模型探测。工具任务按并发上限分批执行，阅读模型请求也可并行，核验和账本写入由 Runner 按序处理。 [任务执行](runtime/runner.py#L968) · [模型阅读调度](runtime/runner.py#L1968)

## 5. `tools/` 如何检索和读取原件

1. [`tools/__init__.py`](tools/__init__.py) 根据 `Sxx` 来源配置装配连接器。[`base.py`](tools/base.py) 定义工具请求、返回结果和连接器上下文的共同约定。
2. [`registry.py`](tools/registry.py) 根据工具名和来源编号分派任务，实施逐源限制、域名检查、幂等和请求预算。一个任务可调用多个来源，读取和重试也可计入请求数。空结果、权限受限、通道故障和重复任务分别保留相应观察。
3. [`connectors/`](tools/connectors/) 实现实际入口。离线通过 `offline.py` 回放本地夹具。在线由 OpenAlex、Crossref、博查、机构目录、公告发布方、企业披露、区域项目或运行记录等相应连接器访问。
4. 搜索命中可以是标题、摘要和 URL，也可以已经带文档版本。对仍需读原件的命中，Runner 可补发 `read_document`，并根据已知主体、来源、预算和文档类型安排优先级。
5. [`reader.py`](tools/reader.py) 和专用读取器将可访问的网页或附件整理成文本和文档版本。辅助模块负责作者署名及单位定位、预算表项目行、项目归属和招采附件等细节。

[`paper_mcp_server.py`](tools/paper_mcp_server.py) 是项目自带的论文检索 MCP，支持聚合检索和四个单源工具。[`paper_mcp_sources.py`](tools/paper_mcp_sources.py) 复用 OpenAlex、Crossref 连接器并实现 arXiv、Google Scholar 检索。[`connectors/paper_mcp.py`](tools/connectors/paper_mcp.py) 将工具返回映射至证据账本，[`mcp_client.py`](tools/mcp_client.py) 负责 stdio 通信。[`web_search.py`](tools/web_search.py) 提供网页搜索供应商适配，[`async_http.py`](tools/async_http.py) 提供模型等网络请求使用的异步 HTTP 传输。 [工具分派](tools/registry.py#L871) · [自动读原件](runtime/runner.py#L1730)

## 6. `evidence/` 如何核验证据和安排补查

证据可来自模型阅读、确定性提取或离线标注。候选统一提交给 [`verifier.py`](evidence/verifier.py)，核验器要回答以下问题。

| 核验环节 | 处理内容 |
| --- | --- |
| 分类 | 判断键是否登记、维度是否匹配、事实类别是否符合配置。 |
| 原文 | 文档和保存的正文是否存在、引文能否定位、页码或段落是否有效。多段引文按各自位置保存，金额、日期和项目角色须能由引文支持。 |
| 范围 | 事实是否对应当前对象、执行单元和机会。集团、基地、个人、机构、采购人和标包分别检查。 |
| 日期和层级 | 对照批次截止日与事实窗口，按文档的实际读取层级限制可支撑的锚点。符合条件的历史材料可作为背景保留。 |
| 同源与冲突 | [`independence.py`](evidence/independence.py) 综合原件标识、链接、内容指纹及衍生关系识别同源。适用范围相同的正反证据可形成冲突，等待补证或人工裁决。 |

`Claim.status` 记录事实的处理结果，`Claim.support` 记录支持、反证或背景性质。**已接纳事实仍按用途使用**。它可以是身份或营收资格依据、窗口事件、背景资料，或符合七维锚点要求的评分证据。 [事实校验](evidence/verifier.py#L945) · [冲突检测](evidence/verifier.py#L1286)

[`academic_originals.py`](evidence/academic_originals.py)、[`project_trace.py`](evidence/project_trace.py)、[`procurement.py`](evidence/procurement.py) 和 [`lot_dossier.py`](evidence/lot_dossier.py) 分别处理高校原件、同项目追证、采购事件和标包文件。Runner 还会提取公开资助、共享设备登记和招采附件事实。通过统一核验后，观察、文档索引、事实与检查点一起提交到 SQLite，正文保存到批次的 `documents/`。 [`gap.py`](evidence/gap.py) 根据冲突、缺维度、置信不足、资格和窗口待核生成缺口，附建议检索卡，供后续轮次使用。 [候选事实汇合](runtime/runner.py#L2052) · [落账事务](store.py#L486) · [生成缺口](evidence/gap.py#L214)

## 7. 机会窗口与 `decision/` 的评分、分档

采购或建设窗口由 Runner 根据已核事实更新。采购意向、开放征集、截止待结果、中标、终止、验收和投运属于具体机会的状态。事件需与采购人、项目或标包对应。开放征集超过明确截止日时，可以进入截止待结果，正式结果由后续原件核验。 [窗口状态](domain.py#L202) · [窗口更新](runtime/runner.py#L2201)

| 模块 | 职责 |
| --- | --- |
| [`scoring.py`](decision/scoring.py) | 对同一机会的已核证据逐维寻找最高成立锚点，保存支撑证据 ID 并计算加权结果。缺证维度留空，0 分要求相应反证。七维齐全才生成正式总分。 |
| [`confidence.py`](decision/confidence.py) | 根据实际支撑维度的证据计算置信，检查来源独立性、时间窗、读取层级和冲突。 |
| [`device.py`](decision/device.py) | 核对集成相关事实，包括设备表版本与行号、双方接口依据及必要的联合验证。 |
| [`tiers.py`](decision/tiers.py) | 依据正式分数、资格、证据置信、机会窗口和硬门槛决定优先、待验证或排除，随后按轨道和档位排序。正式名次只分配给有正式总分的记录。 |

维度贡献按 `权重 × 维度分 ÷ 5` 计算。缺维时，下限是所有已成立维度的贡献之和，上限为下限加全部缺项权重，覆盖率为 `1 − (上限 − 下限) ÷ 100`。因此覆盖率反映的是**有评分锚点的维度权重**，已接纳事实的数量另行记录。 [评分汇总](decision/scoring.py#L588) · [优先与排除门槛](decision/tiers.py#L143)

## 8. 研究结束、快照与报告发布

Runner 在机会结束后保存评分、分档、停止原因和补证事项。批次层再做排序并写入 `Snapshot`。`stage` 表示当前流程阶段，`research_status` 表示研究完成度，`window_status` 表示现实业务窗口，`tier` 表示名单分档。四者各有独立含义。部分完成的批次也可以冻结已有结果并发布报告，把缺维和待补证事项保留下来。`reported` 表示报告通过发布校验并生成。 [机会收口](runtime/runner.py#L2621) · [批次快照](runtime/runner.py#L2682)

`app.generate_reports()` 从冻结快照和账本读取数据，核对规则摘要、批次口径、证据摘要、评分记录和原文引用，先在临时目录生成，再发布到 `reports/`。主程序使用已配置的智谱 API 撰写详细正文。单独运行报告命令可使用原批次快照重新生成正文。 [发布前校验](app.py#L738) · [证据可追溯性检查](reporting/publish.py#L31)

| 模块 | 输出或检查 |
| --- | --- |
| [`reader.py`](reporting/reader.py) | 简洁版 `summary.md`，并为详细报告提供冻结证据和原文定位。 |
| [`narrative.py`](reporting/narrative.py) | 调用智谱 API 生成 `report.md`。按小问题提供已核依据、适用范围和待复核项，校验正文引用、数字和冻结状态后插入原文链接。 |
| [`report.py`](reporting/report.py) | 评分和证据的回链校验，以及供调用方使用的技术报告渲染。 |
| [`analysis.py`](reporting/analysis.py) | 生成和校验结构化分析 `analysis.json`。 |
| [`workbook.py`](reporting/workbook.py) | `candidates.xlsx`。缺少 `openpyxl` 时按工作表输出 CSV。 |
| [`rejections.py`](reporting/rejections.py) | 在适用时导出被拒候选事实及原因，便于复核。 |
| [`publish.py`](reporting/publish.py) | 检查报告结构和证据回链，生成可导出的审计日志。 |

`reports/manifest.json` 记录产物清单和发布校验结果，`metrics.json` 记录运行指标，`run_journal.jsonl` 可按机会 ID、任务 ID 和事件类型回查。原始运行事件保存在 SQLite `audit` 表。 [报告产物](app.py#L784) · [审计记录](store.py#L1001)

## 9. 包根目录的公共模块

| 文件 | 职责 |
| --- | --- |
| [`__main__.py`](__main__.py)、[`cli.py`](cli.py)、[`app.py`](app.py) | 命令入口、参数分派和批次生命周期。 |
| [`config.py`](config.py)、[`env.py`](env.py) | 加载和校验版本化规则，读取 `.env` 与环境变量。 |
| [`ingest.py`](ingest.py)、[`domain.py`](domain.py) | 名单受理和归一化，定义研究记录、状态、原因码和动作契约。 |
| [`store.py`](store.py) | SQLite 表结构、正文索引、证据关联、幂等键、预算、检查点和快照。 |
| [`events.py`](events.py)、[`printer.py`](printer.py) | 事件契约、事件总线和终端进度。事件通常先保存到审计账本，再发布给观察者。 |
| [`errors.py`](errors.py)、[`util.py`](util.py)、[`__init__.py`](__init__.py) | 统一错误类型、日期和文本规范化、脱敏、哈希与序列化、包版本等公共能力。 |

阅读源码时，可以先顺着 [`app.run_batch()`](app.py#L428) 看依赖怎样装配，再读 [`ResearchRunner._round()`](runtime/runner.py#L716) 看一轮怎样执行，最后从 [`verify_claim()`](evidence/verifier.py#L945) 和 [`evaluate_opportunity()`](decision/scoring.py#L588) 跟到最终事实和评分。
