# 设计条目 → 实现 → 验证 追溯表

本表把业务设计方案 与技术设计中的可验证要求逐条映射到代码与测试，便于研发评审按条目抽查。
路径均相对仓库根；测试文件在 `tests/`。行号会随实现演进变化，以模块与函数名为准。

## 1. 业务设计方案

| 业务设计条目 | 要求要点 | 实现位置 | 验证 |
| - | - | - | - |
| §1 输入校验 | 学术/产业两类名单；至少姓名或可唯一消歧简称；设备表可后补；供应商客户反查返回暂不支持；对象不明暂停受影响行 | `mca_harness/ingest.py`（表头识别、去重、待澄清、不支持表）、`app.create_run` | `tests/test_ingest.py`、`test_acceptance.MixedInputAndBanTests` |
| §1 计数与回执 | 原始行 = 去重对象 + 重复合并 + 待澄清 + 暂不支持；机会拆分另计；>150 **批次级**首查 20（两轨保底、按实体占比分配）、预留 4 个低公开度、固定种子、未抽中写未评估 | `ingest.py` `_plan_sampling/plan_batch_sampling`、`app.create_run` 合并后统一抽样；`config/thresholds.v1.json` batch | `test_ingest.py`、`test_fixes.IntakeFixesTests.test_batch_sampling_is_global_across_tracks`、E2E |
| §1 时间口径 | 截止日 T；默认 36 个月，项目/背景最多 60 个月，两端含当日 | `util.window_start/in_window`；`config/thresholds` time_windows；`evidence/verifier.window_months_for` | `tests/test_core.py` 日期窗、`test_verifier.py` 时间窗 |
| §2 画像与排除 | 学术=人/PI，有材料实验或平台任务；产业=法人/基地，营收≥5 亿；硬门槛与硬排除；只关机会不关机构 | `ingest.py` 身份与 attrs、`decision/scoring.qualification_gate`、`decision/tiers.tier_for` | `test_scoring.py`、`test_tiers.py`、`test_acceptance` 禁联与资格用例 |
| §3.1 六入口 | 人/任务/样品流/钱/资产/生产监管六类入口对应检索卡 | `config/cards/cards.v1.json` Q01–Q26 与来源映射；`docs/DATA_SOURCES.md` | 配置加载强校验（`test_core.ConfigTests`）+ 卡片内容脚本核对 |
| §3.2 渠道与时间窗 | 36 个来源入口、逐来源可读层级与访问条件 | `config/sources/sources.v1.json`、`tools/connectors/*` | `test_tools.py` 状态映射；`app.doctor` |
| §3.3 六条搜索 | 两轮查询（先买方/作者，后编号/相反事件） | `runtime/planner.py` 卡片模板渲染 + 采购机会优先 Q15/Q14；`runtime/runner.py` 定向补查 | `test_acceptance.ClosedLotTests`、E2E |
| §3.4 扩大与停止 | 同源重复 `S_REPEAT_SOURCE`、连续无新增、访问/预算/墙钟 `S_CUTOFF_REACHED`、禁联/窗口终结立即停止、结论可复核即停止 | `runtime/runner.py` stop conditions；`config/thresholds` stop_conditions | `test_acceptance`（预算、blocked、幂等）、`test_fixes`（截止/阶段机）、`test_tools.py` |
| §3.5 公开记录检验 | 四条公开事件作为规则回归（中标关闭、预约规则≠积压、集团披露不落到基地、论文/新闻同源） | `fixtures/public_events/*` + `scripts/capture_public_records.py`、`scripts/annotate_public_records.py` | `test_acceptance.SameOriginalEventTests` / `GroupScopeTests` / `ClosedLotTests`；`test_verifier.py` |
| §3.6 30 卡 / 36 源 | 卡号（Q01–Q30）、任务名、双语模板、误判排查、来源能力（36 登记来源） | `config/cards/cards.v1.json`、`config/sources/sources.v1.json` | `config.load_config` 强校验；`docs/DATA_SOURCES.md` |
| §4 评分表 | 七维权重、0–5 锚点、S/L/U、覆盖率、0 分需反证、缺证留空、设备表 3/4/5 **严格门槛**（版本+行号+接口文档，5 分需联合验证）、集团口径限制 | `mca_harness/decision/{scoring,tiers,device}.py`、`config/rubric.v1.json`、`evidence/verifier.py` | `test_scoring.py`（业务设计算例 63/78/72/66）、`test_tiers.py`、`test_verifier.py`、`test_fixes.StrictDeviceAndConflictTests` |
| §4 绑定证据 | 每分值绑定本机会同维度记录，保留证据 ID、机会、原件、来源类型、URL、定位、日期、事实、判断键、支持或反证及适用单元 | `domain.Claim`、`store` 表结构、`reporting/report.py` §3.4/§4 | `test_reporting.py`、E2E 报告含 `C-` 证据 ID |
| §5 三档与排序 | 优先/待验证/排除；硬排除优先；优先需窗口在研/意向/征集 + 资格 + 学术材料实验硬门槛；排序五键；无正式分排档末；同对象代表机会 | `decision/tiers.py`（`tier_for/_hard_gate_evidence/representative_scores`）、`reporting/report.py` §5 | `test_tiers.py`、`test_acceptance.BoundaryTests.test_tier_boundaries`、`test_fixes.WindowLifecycleTests`、`test_reporting_deliverables` |
| §5 补证队列 | 先主体/窗口/禁项，再高权重缺维；保留停止原因 | `evidence/gap.py`、`reporting/report.py` §8 | `test_gap.py`、E2E 报告 §8 |
| §6 需求推导 | 七类材料场景、一期配置假设、改选条件；结构化需求卡；接口四层核对；设备映射全字段（样品/载具/接口/部署/文档依据/最弱环节） | `config/scenarios.v1.json`、`config/rubric.v1.json`（INT-L1–L4）、`decision/device.py`、`reporting/report.py` §6 | `test_reporting_deliverables.py`、`docs/DEVICE_TABLE.md`、E2E 报告 §6 |
| §7 风险与合规 | 同源识别、同判断和单元的正反证冲突、时效、入库 PII 脱敏、留存检查、受控删除和发布权限 | `evidence/verifier.py`、`store._write_text_and_index`（`util.redact_pii`）、`app.prune_run`、`app.generate_reports` 权限、`config/policy.v1.json` | `test_verifier.py`、`test_fixes`（PII/权限/留存）、`test_acceptance.MixedInputAndBanTests` |
| §8.1 六步工作流 | 受理→画像→学术→产业→核验评分→交接 | `runtime/runner.py` 阶段机 + `app.py` | E2E 报告八节结构 |
| §8.2 试点与量化 | 独立样品数、中位/P90 周转、人工分钟、返测率、ID 关联成功率；四角色交付；试点卡模板不得虚构数值 | `config/report_map.v1.json` role_handoff/pilot_card、`reporting/report.py` §8.1–8.3 | `test_reporting.py`、`test_reporting_deliverables.py` |
| §8.3 工程交接 | batch/entity/opportunity/evidence/score/action 最小记录；用批次+机会+原件+判断键去重；中断只补失败来源 | `store.py` 表结构、幂等键、检查点、证据摘要 | `test_core.py`、`test_acceptance.IdempotencyAndResumeTests` |
| §8.3 验收指标 | 证据可追溯率、原机会误判开放率、主体误归率、Precision@K、查漏效率 | 可追溯性在 `reporting/report.traceability_check` 与 `app.compute_metrics`；其余为业务评测指标，本仓库提供冻结视图与导出以便人工抽核，不虚构数值 | `test_acceptance.EndToEndFixtureBatchTests`、`test_fixes.IntakeFixesTests.test_metrics_and_prune_are_available` |

## 2. 技术设计

| 条目 | 要求要点 | 实现位置 | 验证 |
| - | - | - | - |
| §1.1 架构 | 宿主控制循环/权限/预算/账本；模型只管规划与抽取；MCP 客户端在宿主 | `runtime/runner.py`、`runtime/policy.py`、`tools/mcp_client.py` | `test_mcp_client.py` |
| §1.2 可恢复任务 | run/entity/opportunity 主键与回执；检查点；规则版本冻结 | `domain.py`、`store.py`、`app.create_run`、`Run.config_digest` | `test_core.py`、`test_acceptance.IdempotencyAndResumeTests` |
| §1.3 模块边界 | playbooks/policy、runtime、adapters、evidence/store、decision/reporting | 同左目录结构；`config/` 版本化 | 全量测试 |
| §2.1 两份手册 | 学术/产业分轨任务、首轮/补查、硬门槛；规划卡池受阶段 `allowed_cards` 约束 | `config/playbooks/*.v1.json`、`runtime/planner._search_for_card`、`runtime/runner` 阶段机 | 加载校验 + E2E 卡号轨迹 + `test_fixes.RuntimeResilienceTests.test_stage_machine_reaches_freezing` |
| §2.2 角色拆分 | 规划/阅读/核验/评分报告的输入视图与写权限分离 | `runtime/planner.py`、`evidence/verifier.py`、`decision/*`、`reporting/*` | `test_scoring.py`、`test_verifier.py`、`test_reporting.py` |
| §3.1 外层固定内层补查 | 六阶段（attribution→planning→executing→verifying→gap_check→freezing，持久化 + 审计）；依赖满足才执行；检索命中自动补读原件；`Q15` 需已有采购人/编号 | `runtime/runner.py`、`runtime/planner.py`、`tools/registry._read_connector` | `test_acceptance`、`test_fixes.LiveReadChainTests`、`RuntimeResilienceTests.test_stage_machine_reaches_freezing` |
| §3.2 工具契约 | `propose_action/search_papers/search_records/read_document/propose_claim/verify_claim/evaluate/render` 字段与约束 | `domain.ActionProposal/ClaimProposal`、`tools/base.py`、`tools/registry.py` | `test_tools.py`、`test_core.DomainValidationTests` |
| §3.2 MCP | initialize/list/call；content/structuredContent/isError；三层错误；全空需记空结果待核 | `tools/mcp_client.py`、`tools/connectors/paper_mcp.py` | `test_mcp_client.py`（含真实 paper-search 探测可选） |
| §3.3 记录关联 | QueryTask/ToolObservation/DocumentVersion/Claim/Gap/Decision 关联与去重 | `domain.py`、`store.py` | `test_core.StoreTests` |
| §4.1 评估输入 | 冻结事实集、锚点、权重、风险、窗口、设备映射、截止日 | `decision/scoring.evaluate_opportunity` | `test_scoring.py` |
| §4.2 四步核验 | 原文可定位、主体单元、时间、来源反证；冲突按同判断键+同单元+时间接近；设备 strict 门槛 | `evidence/verifier.py` | `test_verifier.py`（逐条理由码）、`test_fixes.StrictDeviceAndConflictTests` |
| §5.1 三类状态 | 研究作业/采购窗口/销售分档分别保存 | `domain.ResearchStatus/WindowStatus/Tier`、`runtime/runner.py` | `test_acceptance.ClosedLotTests` |
| §5.2 下一动作 | 主体不清→澄清；采购事件→Q15；冲突→Q26；缺维→按权重选卡；重复/受限/预算→停止 | `runtime/planner.py`、`runtime/runner.py`、`evidence/gap.py` | `test_gap.py`、`test_acceptance` |
| §5.2 预算 | 每机会两入口、最多两轮、真实线程并发≤2、批次总请求/墙钟/模型调用上限；相同任务不重复执行 | `config/thresholds.budgets`、`runtime/policy.PolicyEnforcer`、`runtime/runner`（预算/截止）、`tools/registry` 幂等 | `test_acceptance.ToolStatusTests`（预算/去重）、`test_fixes.RuntimeResilienceTests.test_batch_deadline_stops_with_cutoff_reason` |
| §7.1 上下文/权限 | 每轮重建上下文；账本持久；凭证在宿主侧；公开/内部/发布分权 | `runtime/context.py`、`config/policy.v1.json`、`runtime/policy.py` | `test_acceptance.MixedInputAndBanTests.test_policy_denies_unlisted_tool_and_domain` |
| §7.2 中断/重复/过期 | 有限退避；任务幂等；观察+原件+正文+证据+检查点单事务；重启补读已提交未读观察并重试失败来源；新版本使下游过期 | `tools/registry.py`、`store.record_observation/_recover`、`runtime/runner._recover_pending_observations`、`app.generate_reports` | `test_core.py`、`test_acceptance.IdempotencyAndResumeTests`、`test_fixes.AtomicEvidenceTests`、E2E resume |
| §8.1 消息走读 | 采购实例：规划→取证→核验→关闭窗口→输出名单去向 | `fixtures/public_events/PE-CCGP-*` + `runtime/runner` | `test_acceptance.ClosedLotTests.test_awarded_lot_closes_its_opportunity_only` |
| §8.2 研发分期 | 冻结契约→最小闭环→真实只读源→影子评估 | 本仓库即冻结契约 + 最小闭环 + 只读源适配；影子评估留待真实批次 | 见 `docs/ACCEPTANCE.md` |
| §8.3 验收场景 | 8 行预期可观察结果 | `tests/test_acceptance.py` 按行组织 | 全部通过（见 ACCEPTANCE） |

## 3. 参考评审中可借鉴机制的落地

| 评审机制 | 落地 |
| - | - |
| MCP 生命周期与三层错误分解 | `tools/mcp_client.py`；`test_mcp_client.py` |
| 聚合首轮侦察 + 单源精查 | `search_papers` / `search_records` 工具路由（`tools/registry.py`） |
| 逐源状态可区分（ok/empty/unknown_empty/partial/degraded/blocked） | `tools/base.ToolResult` 与 `ObsStatus` |
| 失败不折叠为空 | 连接器异常一律映射为 degraded/blocked；`test_tools.py` |
| 来源家族与版本关系、去重 | `evidence/independence.py`；文档内容定址与 `source_family` |
| 有界检索循环与停止条件 | `runtime/runner.py`、`config/thresholds.stop_conditions` |
| 分类/推导与数据执行器分离 | 研究规则在 `config/` 与 `runtime/`，连接器可替换 |
| 质量口径（Recall@K/状态可靠性） | 报告提供冻结视图与逐条证据，业务评测指标待真实批次 |

## 4. 明确未实现 / 不在默认权限

| 项 | 原因 |
| - | - |
| 需授权账号或书面许可的批量获取（如 S09/S10 批量接口、TED/EPO） | 默认走博查自动发现与读原件；无凭据/权限返回 blocked 并记缺口，不转人工；取得许可后再接连接器 |
| robots.txt/来源条款自动协商、`Retry-After` 精细退避 | 未实现；当前只做域白名单、固定一次有界重试与状态映射 |
| 跨批次缓存与规则/公告变化后的受影响机会重算 | 未实现；当前以批次内冻结+重放保证一致性 |
| 付费专利库、客户 CRM、私域联系方式 | 未授权；policy 默认禁止 |
| 外联、报价、设备控制、CRM 写回 | 默认输出仅内部研究与草稿；这些动作需另行授权（`outreach` 权限未接任何执行器） |
| 设备接口/SDK/数据部署的 4/5 档集成评分 | 产品册未披露；strict 门槛下需客户与厂商双方文档或联合验证记录 |
| 真实销售转化、命中率、覆盖率、Precision@K | 无真实批次与人工标签；`mca metrics` 只算冻结账本可复核的结构指标 |
| 中文全文库与 MCP 的规模化检索质量 | 通过接口可接；真实召回/配额/成本未做规模化测量 |


---

## 5. 第二批报告产品化追溯（2026-11-25）

| 要求 | 实现 | 验证 |
|---|---|---|
| 单轮 Agent 自主分析、不中断 | `runtime/react.py` ReAct 策略；`runtime/runner.py` 重试/熔断/异常边界 | `test_agentic.ReActPolicyTests/ToolResilienceTests` |
| 海量数据上下文可控 | `runtime/context_budget.py` 预算、分层、裁剪、provenance | `ContextBudgetTests`、`LlmPlannerContextTests` |
| 客观分析报告 | `reporting/analysis.py` 结论三态/证据/限制；`reporting/publish.py` 发布校验 | `test_analysis.py`、`PublicationTests` |
| 结构化运行日志 | `store.list_event_rows` + `reports/run_journal.jsonl` + `metrics.json` | `PublicationTests` |
| 模型失败/工具失败降级 | ReAct fallback、runner 重试/熔断、报告校验拒绝发布 | 同上；`test_agentic` 错误注入 |
| 本地浏览器交互层 | `chainlit_app.py`、`chainlit_history_store.py`、`chainlit_followup.py`（与 CLI 批处理共用 `app.py`） | `tests/test_chainlit_*.py` |

## 6. 检索排序、七维语义复核与售前交付追溯（2026-12 更新）

| 能力项 | 实现位置 | 验证 |
| --- | --- | --- |
| 混合检索、相关性过滤、低收益换路与学术关系回查 | `runtime/hybrid_retrieval.py`、`runtime/retrieval_relevance.py`、`runtime/retrieval_routes.py`、`runtime/academic_relations.py`、`runtime/gap_search.py` | `test_hybrid_retrieval.py`、`test_retrieval_relevance.py`、`test_retrieval_routes.py`、`test_academic_relations.py`、`test_retrieval_dag.py` |
| 本机多语言 E5 向量重排、长文分块选段与可选 mMARCO 跨编码器精排 | `runtime/local_embedding.py`、`runtime/cross_encoder.py`、`runtime/passage_ranking.py`、`runtime/read_ranking.py`、`scripts/install_read_embedding.py`、`scripts/install_read_reranker.py` | `test_local_ranking.py`、`test_cross_encoder.py`、`test_passage_semantic_recall.py`、`test_read_gap_ranking.py` |
| 软化前置筛选、边缘候选复判、拒绝审计与单次核验补救 | `runtime/candidate_review.py`、`runtime/lead_review.py`、`runtime/rejection_audit.py`、`runtime/verification_recovery.py` | `test_candidate_review.py`、`test_lead_review.py`、`test_rejection_recheck.py`、`test_verification_recovery.py`、`test_soft_admission.py`、`test_admission_dag.py` |
| 自动化边界降级、财报表头核验与七维 44 键独立语义复核 | `evidence/automation_scope.py`、`evidence/financial_tables.py`、`evidence/verifier.py`、`runtime/semantic_claims.py`、`runtime/semantic_review.py` | `test_evidence_scope_downgrade.py`、`test_semantic_claims.py`、`test_semantic_equivalence.py`、`test_seven_equivalence.py` |
| 售前初评、七维雷达图与报告人工复核声明 | `reporting/presales.py`、`reporting/reader.py`、`reporting/radar.py`、`reporting/q_radar.py`、`reporting/workbook.py` | `test_presales_assessments.py`、`test_score_radar.py`、`test_information_signals.py` |
