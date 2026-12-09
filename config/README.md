# Agent 配置说明

`config/` 是材料领域潜在商业客户发掘 Agent 的版本化规则目录。它把 [V2 业务方案](../材料领域潜在商业客户发掘%20Agent%20设计方案%20V2.md) 和 [Harness 技术设计](../材料客户发掘%20Agent%20与%20Harness%20技术设计.md) 中的检索、核验、评分和报告要求转成程序可读取的配置。

项目的 [`dataset/`](../dataset/) 提供待研究的学者和企业名单，[`runs/`](../runs/) 保存各批次的证据、评分、审计和报告，[`audit/`](../audit/) 保存人才名单复核用的导出、缓存与核验结果。模型地址、模型名和 API 密钥通过 [`.env` 或环境变量](../README.md#11-llm智谱openai-compatible配置) 提供。

## 配置文件

| 文件 | 作用 |
| --- | --- |
| [`manifest.json`](manifest.json) | 登记各配置的路径和版本。加载器从这里定位规则文件，校验交叉引用并生成配置摘要。 |
| [`playbooks/academic.v1.json`](playbooks/academic.v1.json) · [`playbooks/industry.v1.json`](playbooks/industry.v1.json) | 学术和产业两套研究手册。登记阶段、首轮候选卡、定向补查卡、阶段交接字段和硬门槛。学术首轮候选为 `Q01–Q06`，产业为 `Q01/Q08/Q09/Q10/Q14`。实际发卡受预算约束，首轮预留的卡可在后续轮次使用。 |
| [`cards/cards.v1.json`](cards/cards.v1.json) | 30 张 `Qxx` 检索作业卡。每张卡定义适用轨道、来源编号、中英文查询模板、应摘录的事实、易误判项和判断键。`source_queries` 为指定来源提供更贴合该来源的检索词。 |
| [`sources/sources.v1.json`](sources/sources.v1.json) | 36 条 `Sxx` 来源声明。登记入口、连接器、访问方式、读取层级、可用字段和启用状态。例如 `S03` 为 OpenAlex，`S04` 为 Crossref，`S33` 为高校官方师资与项目目录。请求和解析由 [连接器](../mca_harness/tools/__init__.py) 实现。 |
| [`rubric.v1.json`](rubric.v1.json) | 登记方向、痛点、购买力、自动化、意愿、集成、合规七个维度，以及两轨权重、事实类别、判断键和各维度的 0–5 分锚点。缺维时保留分数区间，正式总分留空。 |
| [`thresholds.v1.json`](thresholds.v1.json) | 管时间窗、资格、抽样、请求与模型调用预算、上下文和停止条件。当前一般证据窗口为 36 个月，科研项目窗口为 60 个月，产业营收资格门槛为 5 亿元。70 和 40 是分档的分数阈值，分档还检查资格及机会窗口。 |
| [`policy.v1.json`](policy.v1.json) | 管工具和域名白名单、权限、数据分类、个人信息、留存及审计字段。当前允许公开检索、候选事实提交和报告生成，外联、报价、设备控制和 CRM 写回关闭。运行审计写入批次的 `ledger.sqlite`。 |
| [`scenarios.v1.json`](scenarios.v1.json) | 7 个材料场景，登记初核问题、一期方案参考、改选条件和关联卡。当前 [报告第 6 节](../mca_harness/reporting/report.py#L1908) 会按材料方向引用场景建议及补证卡号。 |
| [`device_table/ciqtek_v2026_04.json`](device_table/ciqtek_v2026_04.json) | 从国仪量子 2026 年 4 月产品册整理的 44 条设备记录，用于试点匹配与集成评估。表中保留出处和已披露能力。集成 4 分要核对双方接口及设备行，5 分还需联合验证记录。 |
| [`report_map.v1.json`](report_map.v1.json) | 定义 Markdown 报告的八节结构、字段和空值提示，以及 Excel 的七张表和列。报告程序据此呈现检索、证据、评分、排序和补证结果。 |

`time_windows.allow_undated_evidence` 当前为 `true`。未标公开日的材料继续核对主体、引文和事实，可用于原件直接支持的判断。正式征集仍有效、采购窗口或当前专项预算等需要明确时点的判断，保留原文作为背景并标注待核。

`budgets.requests_per_opportunity` 当前允许每个机会最多 150 次实际检索与回读请求，`budgets.requests_per_run` 允许整批最多 3,600 次，`budgets.model_calls_per_opportunity` 单独限制每个机会的研究模型调用，当前为 120 次。`batch.large_batch_threshold` 的 150 指名单对象数，超过该数量时进入首轮抽样。 [预算与抽样配置](thresholds.v1.json)

## 编排试验配置

| 键 | 默认值 | 作用 |
| --- | --- | --- |
| `scheduling.rolling` | `false` | 开启后，按前置结果补充空闲工具槽。同级任务优先推进能解锁更长依赖链的工作。 |
| `scheduling.active_opportunities` | `1` | 同一个批次内活跃的独立机会数，试点用 2。已核实的正式窗口截止日用于批内优先级。 |
| `scheduling.parallel_first_probes` | `false` | 需要开启 `rolling`。每张适用卡在机会和批次两级预算内取得一次首次请求，后续调用共享余额。 |
| `scheduling.external_in_flight` | `2` | 研究进程内公开检索、直接回读和论文 MCP 上游调用共享的在途上限。 |
| `scheduling.per_origin_in_flight` | `1` | 同一上游主机的在途上限。HTTP 429 按 `Retry-After` 暂缓该上游，其他就绪上游仍可派发。 |
| `scheduling.model_in_flight` | `2` | 研究规划、阅读和复核的模型调用共享的进程内在途上限。 |

CLI 的试验模式只调整前三项，资源容量继续取批次配置。首次运行后，有效设置写入账本的运行时快照。已有历史批次快照缺少 `scheduling` 时沿用原编排。进程内限制覆盖同一进程的活跃批次，每次由论文 MCP 代理的查询按宿主观察到的 RPC 计，并使用连接器返回的分源状态。 [批次运行入口](../mca_harness/app.py)

达到批次时限后停止派新工作，收存已返回结果。确认未发出的请求可以续跑，已经发出且结果无凭据时保留待核回执。每次续跑的墙钟预算从本次批次启动计时。 [时间和请求调度](../mca_harness/runtime/scheduling.py)

## 身份卡和来源标记怎样配合

以学术轨的一条名单为例，导入后先生成包含规范姓名、单位和身份状态的对象记录。手册将 `Q01` 放入首轮候选，卡上登记了 `S33` 高校官方目录、`S01` ORCID、`S02` ROR 和 `S29` 博查。找到原件后，核验器检查姓名、任职关系和引文。核实的身份事实可使用 `DIR-IDENTITY` 判断键，归入 `direction.identity`，用于资格判定。材料方向得分由实际方法、实验或任务类证据支撑。 [身份卡](cards/cards.v1.json#L5) · [判断键](rubric.v1.json#L399) · [资格判定](../mca_harness/decision/scoring.py#L458)

`source_id` 记录渠道，`access_level` 记录实际读取层级，`source_family` 等字段用于识别同一原件及其衍生记录。比如同一篇论文经 OpenAlex 和 Crossref 各命中一次，仍只形成一份独立来源。当前规则下，索引和元数据最多支撑 2 分锚点，摘要最多支撑 3 分锚点。定位得到的单份原件可以支持其直接证明的事实。 [读取层级](thresholds.v1.json#L16) · [同源判定](../mca_harness/evidence/independence.py)

`S33` 按姓名和单位发现高校的公开师资、项目和实验室页面。`S08` 按单位和设备词发现校方共享平台，再沿公开目录链接或站内检索入口读取设备登记。两路先核对官网归属，再回读具体原件。 [来源与读取方式](../docs/DATA_SOURCES.md)

Q03、Q06、Q10、Q12、Q13 和 Q24 扩展了原件入口。这些卡的候选原件按优先级安排回读，阅读时带上检索卡的问题。Q27 核专项立项与改造，Q28 核实际运行基线，Q29 核客户现场对接条件，Q30 核使用与试点决策职责。开启 `budgets.complete_q_coverage` 时，单对象主机会按手册顺序安排首次核验，并从逐卡回执查看支持证据、来源受限和待核前置条件。 [Q 卡与 S 来源映射](../docs/DATA_SOURCES.md)

## 批次快照和修改检查

- **产业购买力低档证据**。`qualification.industry_issuer_rd_expense_weak` 允许上市法人主体研究凭官方年报母公司单体利润表中的本期研发费用取得购买力 1/5。须核对财年、币种、行列和法人归属。项目经费、设备预算及采购窗口分别核验。 [财务表格核验](../mca_harness/evidence/financial_tables.py)
- **配置何时生效**。导入名单时，Agent 把所用 JSON 规则复制到 `runs/<run_id>/config_snapshot/`，将 `config_digest` 写入批次记录。已有快照的批次在续跑和出报告时从快照加载规则并比对摘要。用修改后的配置验证行为时，新建一个批次。 [快照逻辑](../mca_harness/app.py#L383)
- **调整卡或新增来源**。更新对应 JSON，核对手册用到的卡号、卡引用的来源和判断键。新来源还要核对现有连接器是否支持、域名是否获准、实际能够读到什么层级。 [来源维护说明](../docs/DATA_SOURCES.md)
- **调整评分或采购窗口**。改分值依据时检查 `rubric` 的事实类别与锚点，改预算、资格或分档门槛时查 `thresholds`。两轨各自的权重总和为 100。更新规则版本时同步检查 `manifest.json` 的版本登记。 [交叉校验](../mca_harness/config.py#L651)
- **更新设备表和报告**。设备表通过 [构建脚本](../scripts/build_device_table.py) 生成，维护方式见 [设备表说明](../docs/DEVICE_TABLE.md)。调整 `report_map` 后可用离线夹具重出报告与工作簿，检查章节、列和证据回链。运行命令见项目快速开始中的「小批试验与夹具演示」。 [项目快速开始](../README.md#1-快速开始)

在项目根目录执行以下加载检查，输出配置路径、摘要、卡和来源数，以及阈值文件自身版本与清单登记版本。该命令只加载本地规则。

```powershell
python -B -c 'from mca_harness.app import load_rules; c = load_rules(); print(c.root, c.digest, len(c.cards), len(c.sources)); print(c.thresholds.version, c.versions.get("thresholds"))'
```

`qualification.academic_evidence_workflow` 和 `qualification.industry_evidence_workflow` 分别启用两轨的三步判断。新批次的 `qualification.parallel_evidence_workflow` 允许在归属已核、材料任务待补时继续判断建设意愿，并在正式需求核定前收集同一执行单元的需求证据。已有批次继续按各自的规则快照运行和生成报告。 [学术业务流程](../mca_harness/README.md#学术轨的三步业务判断) · [产业业务流程](../mca_harness/README.md#产业轨的三步业务判断)

`qualification.official_grant_routing` 为可辨认资助方的编号优先选择其公开原件域。`budgets.evidence_history_ranking` 按本机会同入口的实际请求、回读和核验结果校准补证排序。缺少历史样本的入口沿用原估计。两项开关随机会所属批次的配置冻结。

`qualification.bounded_weak_evidence` 允许带原文和归属的有限事实参加低档计分。校方明确同一团队的研究获资助计购买力弱信号，发行人正式披露的具名子工程在建进展计建设意愿的部分证据。高档、专项预算和采购状态按各自的原件要求判断。该开关随批次配置冻结。

`qualification.bounded_partial_evidence` 将具名团队的实际样品和方法、具名工程期末在建账面价值、同一标包明确的接口要求及厂矿具名系统的实际试运行纳入低档核验。引文仅支持所述样品流程、账面记录、技术要求或试运行场景。长期在用、协议接入、可支配经费和当前采购状态另行核验。旧批次未配置该项时沿用原规则。

`qualification.bounded_joint_paper_digital_workflow` 允许同一篇公开论文的数字化研究流程建立自动化与数字化基础 1 档。须在论文正文中定位目标作者的明确参与、同部门共同作者的实际实现或运行、两人的单位映射。仪器或软硬件在用、集成、经费和采购仍各自核验。旧批次未配置该项时沿用原规则。
