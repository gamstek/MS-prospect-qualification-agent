# 验收记录

本文件记录实现完成后可复现的验收结果，包括测试清单、技术设计 §8.3 场景对照、公开记录回归、
演示批次与未测量项。命令均在项目根目录执行。自动回归与真实在线批次分别记录。

前五节保留历史验收记录。当时的置信等级已移除。当前覆盖匹配、同源和分档的测试见 `test_verifier.py`、`test_source_independence.py` 和 `test_tiers.py`。

解释器：项目虚拟环境 Python 3.10+（推荐 `.venv/Scripts/python.exe` 或 `.tools/chainlit-venv/Scripts/python.exe`，
（Python 3.12，openpyxl 3.1.5；`pypdf` 仅构建期需要）。若你的环境不同，把 `python` 换成对应解释器即可。

## 1. 测试清单（593 例通过）

| 测试文件 | 用例数 | 覆盖 |
| - | -: | - |
| `tests/test_core.py` | 22 | 时间窗（含端点）、月运算、引文定位、配置交叉校验、SQLite 账本（事务/幂等/序列/检查点/内容定址） |
| `tests/test_cli.py` | 9 | CLI 参数、自检、冻结、报告失败退出码以及发布失败时原有产物恢复 |
| `tests/test_tools.py` | 113 | 状态六态聚合、逐源计数、重试、预算预检、幂等、离线夹具主体/来源门控、HTML/PDF/JSON 读取、策略域、Crossref 作者/机构字段查询与作者后过滤 |
| `tests/test_mcp_client.py` | 16 | MCP stdio 握手、tools/list、tools/call、三层错误、超时/崩溃、真实 paper-search 探测（可选） |
| `tests/test_verifier.py` | 54 | 四步核验、理由码、读取层级上限、集团口径、设备表 3/4/5 门、冲突、资格、时间窗 |
| `tests/test_scoring.py` | 42 | 七维锚点、S/L/U、覆盖率、业务设计算例 63/78/72/66、缺证留空、0 分反证、设备门槛、集团限制 |
| `tests/test_confidence.py` | 34 | 来源独立性、同 DOI/转载/论文+新闻、manual 转录上限、冲突降置信 |
| `tests/test_tiers.py` | 22 | 70/40 边界、硬排除、截止当日复核、临近截止排序 |
| `tests/test_gap.py` | 17 | 缺口来源、权重顺序、建议卡、优先级、稳定 gap_id |
| `tests/test_ingest.py` | 47 | 真实四个 dataset 回执闭合、去重/待澄清/暂不支持、抽样（100/20/4）、企业营收口径、文本输入 |
| `tests/test_reporting.py` | 40 | 八节报告、执行摘要/一眼结论、空节“无／不适用”、证据 ID 绑定、可追溯性、xlsx 七表、CSV 兜底、公式转义 |
| `tests/test_acceptance.py` | 25 | 技术设计 §8.3 验收场景逐行 + 端到端冻结/报告/重放 |
| `tests/test_fixes.py` | 33 | 审计回归、窗口过期、标包隔离、更正与同日冲突、并发阅读诊断、续跑及证据事务 |
| `tests/test_reporting_deliverables.py` | 21 | §2 角色、§3.3 URL/事件日/财年、§5 代表机会、§6 设备映射/接口四层/需求卡、§8 试点卡/角色交付、工作簿新增列 |
| `tests/test_agentic.py` | 18 | 上下文预算装配、受控 ReAct（策略/回退/默认开关）、工具重试与来源熔断、报告发布分析/日志/指标、首轮 Q01–Q06 覆盖与宿主补齐模型窄计划 |
| `tests/test_analysis.py` | 30 | 客观分析文档：结论三态、证据解析、伪造 ID/计数/摘要校验、Markdown 渲染 |
| `tests/test_env.py` | 10 | `.env` 解析/加载优先级、宿主机 LLM 无 Key 守卫、本地无鉴权例外 |
| `tests/test_events.py` | 8 | 固定 EventType 枚举、EventBus 扇出/异常隔离、Store 持久化+发布、StdoutPrinter 渲染/心跳、run 生命周期事件、CLI progress 参数 |
| `tests/test_web_search.py` | 13 | 博查发现与鉴权、相关性诊断入账、原件正文等级、空 PDF 与跳转白名单 |
| `tests/test_async_runtime.py` | 17 | AsyncRuntime 超时/取消、AsyncHttpClient POST/chunked/超时/取消、LLM async 传输、runner 取消、连接器能力标记 |

使用 coverage 7.17.5 对 `mca_harness` 测得总行覆盖率 **85%**。

汇总命令与结果：

```text
python -m unittest discover -s tests -t .
Ran 593 tests
OK
```

## 2. 技术设计 §8.3 验收场景对照

| §8.3 输入条件 | 预期可观察结果 | 对应用例 | 实测 |
| - | - | - | - |
| 同一 DOI 出现在两个索引，或同一采购公告被转载 | 保留两个入口、一个原始事件；高置信独立来源数不增加 | `SameOriginalEventTests.test_two_indexes_of_same_doi_are_one_original_event`、`test_paper_and_university_news_do_not_add_independence` | 两条 claim 均入账（2 个文档版本），`independent_source_count=1`，`distinct_source_families=1`，维度置信不为高 |
| 论文只有计算候选，摘要未披露实际样品量 | 工序和样品数保留待核；不产生高通量实物痛点分 | `ComputationalOnlyTests.test_computational_claim_does_not_score_pain`、`test_abstract_cannot_support_high_anchor` | 计算类 claim 被拒 `R_QUOTE_NOT_FOUND`；痛点维度 `anchor=None`；摘要层证据不能支持 5 档（`R_ACCESS_LEVEL_INSUFFICIENT`） |
| 集团平台已建成，具体基地或预算未披露 | 集团事实保留，基地购买力和新购意愿留空，触发 Q08/Q16 | `GroupScopeTests.test_annual_report_group_facts_are_qualification_only` | 年报 4 条集团口径事实全部接纳（1 条资格类 + 3 条背景），购买力/意愿/自动化锚点均为空；资格 pass；缺口建议卡非空 |
| 同包已中标，之后出现不同编号的改造公告 | 关闭原新购；只有新公告主体、时间和独立标的核实后才新建机会 | `ClosedLotTests.test_awarded_lot_closes_its_opportunity_only`、`test_new_independent_task_stays_researchable` | 绑定 `project_ref=OITC-G260571611` 的机会 `window_status=awarded`、tier=excluded；同机构另一机会 unknown、仍有缺口，可继续研究 |
| 工具空返回、超时、受限或只有部分来源成功 | 保留不同状态，已成功结果继续使用；预算耗尽能形成有缺口的报告 | `ToolStatusTests.test_empty_unknown_empty_blocked_and_partial_are_distinct`、`test_budget_exhaustion_does_not_execute_more_requests` | `ok/empty/partial/blocked` 可区分；预算预检直接 blocked 且不调用连接器；批次在预算内仍产出评分与缺口（R-DEMO-MAIN：20 条评分 / 160 条缺口） |
| 同一已提交任务被重复投递，或发布前进程中断 | 证据只入账一次，恢复后同一冻结证据集和规则导出同一分档及顺位 | `IdempotencyAndResumeTests.*`、`EndToEndFixtureBatchTests.test_resume_is_idempotent`、`TestStore` 事务用例 | 重跑后 accepted claims 与 evidence_digest 不变，`score_id` 相同；`resume=True` 跳过已冻结机会且计数不变 |
| 缺维、无设备表、弱证高分，或处于 39/40/69/70 边界 | 保留上下限，设备项按 3/4/5 门槛；低置信待验证，阈值与硬排除次序一致 | `BoundaryTests.*` | 39.9→排除、40.0→待验证、69.9→待验证、70.0→优先；缺维 `S=None, L=3, U=88, coverage=0.15`；无设备表时集成 ≤3 且 4 分 claim 被拒 |
| 用户输入混合或不支持名单，或出现禁联标记 | 分轨、受影响行澄清或暂不支持回执、禁联终止均有明确状态 | `MixedInputAndBanTests.*` | 供应商客户表计入暂不支持 1 行、企业表正常受理、闭合通过；禁联反证 claim 触发 compliance=0 且 tier=excluded；未登记工具/域被策略拒绝 |

### 2.1 报告产品化（第二批，2026-11-25 增补）

| 改造项 | 可观察结果 | 对应用例 |
| - | - | - |
| 上下文装配/预算 | 规划与阅读提示按 token/字符预算分层、裁剪、保留 document_id/claim_id 与可回链引文；确定性模式行为不变 | `test_agentic.ContextBudgetTests.*`、`LlmPlannerContextTests` |
| 受控 ReAct | 仅作为 planner 策略：严格动作 schema/卡号校验；无效输出一次修复后回退确定性规划器；工具错误在提示可见 | `ReActPolicyTests.*` |
| 工具韧性 | 单任务异常重试一次；同源连续失败触发来源熔断；任务失败不抛穿批次 | `ToolResilienceTests.*` |
| 客观分析报告 | 生成 `analysis.json`/`analysis.md`；结论分 supported/no_formal_score/insufficient_evidence；发布前校验无伪造证据、无占位符、八节完整 | `test_analysis.*`、`test_agentic.PublicationTests`、`test_agentic.PublicationTests.test_publish_validator_rejects_unknown_claim_id` |
| 结构化运行日志 | `reports/run_journal.jsonl` 由审计表结构化导出，`metrics.json` 提供可复核结构指标；manifest 记录发布校验 | `PublicationTests.test_generate_reports_writes_analysis_gate_journal_and_metrics` |

### 2.2 审计整改验收（2026-11-25 增补）

| 审计问题 | 修复后的可观察结果 | 对应用例 |
| - | - | - |
| `--live` 只有检索、没有证据 | 检索命中无原件时自动生成 read 任务，源级读取返回带标题/日期/摘要的类型化文档，规则读者产出可核事实；无关命中不写成事实 | `LiveReadChainTests.*` |
| 观察/证据/检查点非同一事务、续跑丢证据 | 观察+原件+正文+证据+检查点单事务；重复投递幂等；重启补读已提交未读观察、失败任务按来源重试 | `AtomicEvidenceTests.*`、`RuntimeResilienceTests.test_failed_tasks_are_requeued_for_resume` |
| 优先档默认不可达；窗口截止/同日冲突/子机会缺失 | 研究/建设任务事实 → in_research；公告截止日写入 window_deadline；同日相反事件保持待核；关闭窗口后的独立项目证据自动建子机会 | `WindowLifecycleTests.*` |
| 设备 4 分门槛过松 | 真实设备表无接口时 INT-BOTH-DOCS 被拒 `R_DEVICE_TABLE_REQUIRED`；评分侧 strict 门槛一致 | `StrictDeviceAndConflictTests.test_real_device_table_without_interfaces_cannot_support_anchor_four` |
| 冲突跨单元误判、无裁决 | 跨基地正反事实不触发冲突；同单元同时间才触发；`resolve-conflict` 记录复核人/理由并重算评分 | `test_cross_unit_opposite_claims_do_not_conflict`、CLI `resolve-conflict` |
| 按文件抽样、混合名单无法受理 | 批次级 100/20/4（学术 18 / 产业 2，两轨保底）；单文件混合自动拆两轨 | `IntakeFixesTests.*` |
| PII/留存/权限只声明不执行 | 入库文本脱敏；`prune` 默认检查、`apply` 才删除；`report_publish`/`claim_submit` 拒绝路径可测 | `test_store_redacts_private_contacts`、`test_report_publish_permission_is_enforced`、`prune` |
| LLM 失败静默 | 回退确定性规划器并写 `llm_fallback` 审计事件，测试覆盖无效输出/端点失败 | `LlmFallbackTests.*` |
| 批次状态与快照不一致 | 先定最终状态再写快照，返回结果、DB、快照 payload 三处一致 | `BatchStatusTests.test_batch_status_matches_db_and_snapshot` |

### 2.3 P0 与 P1 回归（2026-11-26）

| 场景 | 可观察结果 |
| - | - |
| 博查发现与读取 | 搜索线索按元数据处理。模拟官方网页正文具备可定位引文和明确公开日，可支持 3 分已核事实。无正文 PDF 维持元数据层级 |
| 过滤与模型诊断 | 被过滤候选的原因可从账本和报告读取。并发阅读中单个任务的超时只计到该任务 |
| 报告发布 | 渲染和校验失败返回非零退出码。模拟工作簿被占用时恢复既有报告产物 |
| 采购窗口 | 同标包的较新更正覆盖较早日期，其他标包单独处理。同日冲突和截止当日进入待核，已过期记录 `S_WINDOW_DEADLINE` |

## 3. 业务方案 §3.5 公开记录回归

四条公开记录已抓取为 `fixtures/public_events/`（其中 ccgp 页面当日 403，按设计记录为人工转录并标注）。
对应关系：

| 公开记录 | 夹具 | 用它能核对的规则 | 用例 |
| - | - | - | - |
| 中科院物理研究所高通量自动化 XRD 中标公告（OITC-G260571611，第二次招标，120 万元） | `PE-CCGP-2026-06-24`（`manual_transcription`） | 中标只关闭对应标包；人工转录置信上限为中；不能写成仍可报名或已验收 | `ClosedLotTests`、`test_verifier` manual 转录用例 |
| 北京工商大学共享中心 XRD 试运行通知（送样至少提前 3 天预约） | `PE-BTBU-2025-02-06`（全文） | 预约规则只证明规则，不等于积压；共享平台预约已数字化 | `test_verifier` 预约规则用例、E2E 口径 |
| 万华化学 2025 年报（两大高通量平台上线、研发投入 48.65 亿元、营业收入 2032.35 亿元） | `PE-CNINFO-2026-04-21-WANHUA`（正文节选） | 集团披露不能直接计基地购买力/痛点；只作资格与背景 | `GroupScopeTests`、E2E 报告 §3.4/§4 |
| 利物浦大学自主实验平台 Nature 论文（2024-11-06）与其大学新闻 | `PE-NATURE-2024-11-06`、`PE-LIVERPOOL-2024-11-06`（同 source_family） | 论文与新闻是同一研究事件，不增加独立来源数；不能推导采购意向 | `SameOriginalEventTests.test_paper_and_university_news_do_not_add_independence` |
| 同一 DOI 的 OpenAlex 与 Crossref 索引记录 | `PE-INDEX-OPENALEX-08173`、`PE-INDEX-CROSSREF-08173` | 两个入口、一个原始事件；索引层不能支持高分 | `SameOriginalEventTests`、`test_verifier` 读取层级用例 |

抓取与标注脚本可重跑（需要网络）：

```powershell
python scripts/capture_public_records.py     # 抓取并保存 meta/text/raw（含 PII 脱敏）
python scripts/annotate_public_records.py    # 校验引文逐字命中 text.txt 后写 claims.json
```

## 4. 评分与置信回归（业务设计 §4/§5）

| 规则 | 期望 | 实测 |
| - | - | - |
| 85% 权重有证，缺 15% 意愿 | L=63、U=78、coverage=0.85、S 留空 | 一致 |
| 意愿补到 3 分 / 1 分 | S=72 / S=66 | 一致 |
| 七维齐全 | S=Σ(权重×锚点/5)，complete | 一致 |
| 0 分 | 必须有反证 | support 声明 0 档被拒；rebuttal 才得 0 |
| 集团口径 | 资格门槛可用，基地购买力/痛点不可用 | 一致 |
| 设备表 | 无表集成≤3；4 分需版本+行号；5 分需联合验证 | 一致（strict 报告另要求双方接口/文档依据） |
| 同源 | 同 DOI/转载/论文+新闻不增加独立来源 | 一致 |

## 5. 演示批次（可复核产物）

以下是 `runs/` 的三份归档批次。2026-11-26 用现行 CLI 离线重跑主批次和夹具批次，分别执行 138 和 27 个任务。
两批均生成综合报告并通过严格发布校验。夹具批次仍有 8 条已核事实，续跑后评分标识和证据摘要一致。

| 批次 | 输入 | 回执 | 结果 |
| - | - | - | - |
| `R-DEMO-MAIN` | `dataset/materials_talent_roster_更新版.xlsx`（学术）+ `dataset/材料领域主要企业名单.xlsx`（产业） | 原始 1934 = 有效 1475 + 重复 373 + 待澄清 86 + 暂不支持 0，闭合通过；**批次级首查 20（学术 18/产业 2）**，未抽中 1455 记未评估 | 20 个机会、80 个检索任务/观察、0 份可复核原件（离线夹具不覆盖这些对象，未编造证据）、20 条评分全部“缺维待验证”、160 条补证项、八节报告 + 七表工作簿（名单表 19 列） |
| `R-DEMO-FIX` | `fixtures/demo_academic.csv`（中科院物理所 2 人、上海交大 1 人）+ `fixtures/demo_industry.csv`（万华化学） | 原始 4 = 有效 4，闭合通过 | 16 个任务、2 份原件、8 条已核事实（全部可回原文）、4 条评分（缺维待验证）、32 条补证项；万华资格通过（2032.35 亿元/CNY/2025/合并）；中科院物理所中标事件按背景记录、不误关其他机会。报告新增 §2.1 采购决策角色、§3.3 URL/事件日、§5 代表机会、§6 设备映射/需求卡、§8.1–8.3 试点与角色交付；`metrics` 证据可追溯率 4/4 |
| `R-DEMO-LIVE` | `fixtures/demo_live_academic.csv`（University of Liverpool 公开可检索实体，仅做链路 smoke） | 原始 1 = 有效 1，闭合通过 | 10 个任务、6 份可复核原件（OpenAlex+Crossref 真实读原件）、2 条候选事实、1 条已核事实（DIR-MENTION，锚点 1；另一条因引文定位/层级被拒）、1 条缺维待验证评分、8 条补证项；`manifest.traceability_issues=[]`、证据可追溯率 100%、停止原因 S_BUDGET。**这是真实链路验证，不是客户结论；重跑需要网络且受上游索引影响。** |

产物与验收：

```text
runs/R-DEMO-FIX/reports/academic_report.md    # 八节，含 §3.4 证据台账与 §4 七维评分
runs/R-DEMO-FIX/reports/industry_report.md
runs/R-DEMO-FIX/reports/summary.md
runs/R-DEMO-FIX/reports/analysis.json          # 客观分析结论/证据/限制（机器可读）
runs/R-DEMO-FIX/reports/analysis.md            # 人可读摘要
runs/R-DEMO-FIX/reports/run_journal.jsonl      # 结构化运行日志
runs/R-DEMO-FIX/reports/metrics.json           # 冻结账本结构指标
runs/R-DEMO-FIX/reports/candidates.xlsx       # 7 个工作表
runs/R-DEMO-FIX/reports/manifest.json         # snapshot_id / evidence_digest / traceability_issues=[]
runs/R-DEMO-FIX/ledger.sqlite                 # 账本（事实、观察、评分、缺口、审计、检查点）
runs/R-DEMO-FIX/config_snapshot/              # 批次冻结的规则副本（后续改规则不影响该批次）
```

`manifest.traceability_issues` 为空；报告只读冻结视图；`R-DEMO-LIVE` 证明 `--live` 下“检索→读原件→核验→报告”链路已通；
`ledger.sqlite` 中每条 accepted fact 都能沿
`claim_id → document_id → documents/<id>.txt` 打开原文定位。

## 6. 内置 MCP 集成探测

```text
python -m mca_harness mcp-probe
backend=bundled, server.name=mca-paper-search, protocol_version=2025-11-25, tool_count=5
```

探针和测试用宿主解释器启动项目模块并验证握手、工具发现及错误分层。`run --live --mcp` 可把 S03/S04
学术来源路由到 MCP `search_papers`（见 `test_mcp_sources_can_route_to_paper_mcp_connector`）。检索结果须
由宿主读原件并经四步核验才能成为证据。离线批次不启用 MCP。

## 7. 未测量 / 不声称的指标

* 业务效果（优先名单 Precision@K、漏检、成交率、每条机会成本）需要真实授权批次与人工标注留出集；
  本仓库提供冻结视图、逐条证据与工作簿导出以便开展该类评测，但**不声称**任何准确率或转化率。
* 在线只读连接器（OpenAlex/Crossref/公开页）有实现与失败状态测试，也真实验证过读原件链路；但未对
  真实站点做规模化压力/配额测量。实时检索召回质量受上游索引限制，演示名单中的中文人名在 OpenAlex
  上可能没有相关命中——这会被如实记为 0 条证据 + 缺口，而不是编造事实。
* robots.txt/来源条款自动协商、`Retry-After` 精细退避、跨批次缓存失效重算仍未实现；`retention`
  提供检查与受控删除，但没有外部队列/定时任务。
* 设备接口、SDK 授权、数据部署与联合验证没有文档依据，因此集成分 4/5 在补证前不可评。
* 中文全文库、付费专利库、CRM 私域数据未接入（不在默认权限内）。

## 8. 技术设计复验（2026-11-28）

以技术设计 §8.3 的八类场景和已存公开证据作为确定性回归，另运行在线公开对照。基线全套 601 项通过。基线覆盖了报告闭环，部分用例只验证错误引文会被驳回。本轮用真实但不支持目标判断的引文补测语义门。

| 技术设计场景 | 本轮验收口径 |
| --- | --- |
| 同一 DOI、多入口与转载 | 保留入口和原件关系。同原件的多条入口归为同一事实来源。 |
| 论文计算候选与共享设施 | 真实计算引文不得证明实物任务或痛点。预约要求可作为流程约束，实际等待需对应原件。 |
| 集团与基地 | 原表营收仅作集团资格依据。分红和常规披露分别不进入购买力和意愿。项目表核对同一行的负责人和编号。 |
| 采购窗口 | Q15 需采购人和项目或包号。关闭只作用于本包，独立后续机会的编号须来自原文。固定采购样例含人工转录原件。 |
| 空、超时、受限和部分成功 | 逐源保留状态以及有用返回。线索按预算读取，编号补查须有可用轮次，官方网页索引日期单独留存。 |
| 重投、中断和发布 | 中途恢复使用已提交检查点，继续未完轮次。新 PDF 的明确页码与对应页引文核对，发布校验引用冻结证据。 |
| 缺维、分档和设备 | 39.9/40 与 69.9/70 边界回放。缺正式总分或窗口待核保留待验证。集成 4/5 档绑定同版本同一设备行，明确登记的必需模块按最弱环节计。 |
| 混合名单、暂不支持与禁联 | 真实混合输入生成学术和产业机会。固定回放验证回执闭合、暂不支持与禁联终止。 |

### 8.1 本次结果

全量执行 `python -B -m unittest discover -s tests -q`，631 项通过。真实小样本均使用 2026-11-28 截止日。

| 对照输入 | 实际结果 |
| --- | --- |
| 裴永茂，北京大学，附官方教师主页 | 读到 4 份原件。北大新版主页的任职和研究方向 2 条、arXiv 作者与方向 1 条通过。旧网页日期仍待核。[综合报告](../runs/archive/R-AGENT-20261128-221138-cdbfc620/reports/report.md) |
| 中金岭南，证券代码 000060 | 核入同一份年报的 5 条事实，从巨潮 PDF 第 25 页提取 2025 年合并营收 60,474,648,764.60 元。集团资格和基地预算分别处理。早期样本的分红与披露日期分类已按原件重验，相关候选被驳回。[综合报告](../runs/archive/R-AGENT-20261128-221517-91813788/reports/report.md) |
| 封东来和中金岭南，混合名单 | 拆成两条不同研究路径。学术核入两条论文方向事实。当时产业年报搜不到，定位到用过长公司名检索，改用证券代码后独立复跑。 [混合批次](../runs/archive/R-VERIFY-MIXED-20261128-215930/reports/report.md) |

裴永茂和中金岭南的最终报告均通过严格发布校验。两批均留在待验证，证据覆盖率分别为 20% 和 15%。复制冻结批次并重新出报告时，快照 ID、证据摘要、摘要及分轨报告内容均一致，仅更新报告生成时间。

本轮的公开小样本用于验证来源、证据归口、可定位性和冻结报告。正式影子评估需独立的人工标注留出集、同预算基线和计时。业务设计原页附件索引可核对权重和阈值，当前可访问接口只返回索引单元格，原 Excel 公式用例尚未重跑。
