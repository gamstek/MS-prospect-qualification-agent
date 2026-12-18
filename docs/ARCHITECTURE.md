# 架构与实现说明

本文件把[业务设计](<材料领域潜在商业客户发掘 Agent 设计方案.md>)和
[技术设计](<材料客户发掘 Agent 与 Harness 技术设计.md>)映射到实际模块。当前默认使用原生调度，
宿主控制 ReAct 可选动作，学术 LangGraph 路径保留为可选试点；回读排序默认采用本机 E5 混合重排（`rules`）与长文分块选段（`hybrid`），支持可选 mMARCO 跨编码器精排，七维全部 44 个正向判断键已接入独立语义复核并在报告中输出人工复核声明。

## 1. 设计文档 → 模块映射

| 技术设计条目 | 实现位置 | 说明 |
| - | - | - |
| §1.2 名单→可恢复研究任务（run/entity/opportunity/回执） | `mca_harness/app.py`、`ingest.py`、`store.py` | 回执闭合、对象与机会主键、机会拆分计数 |
| §1.3 `playbooks` 与 `policy` | `config/playbooks/*.v1.json`、`config/policy.v1.json`、`config.py` | 版本化配置；批次启动冻结 `config_digest` |
| §1.3 `runtime`（ResearchRunner/调度/权限预算/上下文） | `runtime/runner.py`、`runtime/policy.py`、`runtime/context.py` | 外层阶段固定，内层按观察补查 |
| §1.3 `adapters`（论文 MCP、采购、披露、机构资料） | `tools/connectors/*`、`tools/mcp_client.py`、`tools/reader.py` | 统一 `ToolResult`/`ToolObservation` |
| §1.3 `evidence` 与 `store` | `evidence/verifier.py`、`evidence/independence.py`、`store.py` | 四步核验、来源家族、SQLite 账本 |
| §1.3 `decision` 与 `reporting` | `decision/scoring.py`、`decision/tiers.py`、`reporting/*` | 纯规则从冻结快照出分档与报告 |
| §2.2 角色拆分（规划/阅读/核验/评分报告） | `runtime/planner.py`、`evidence/verifier.py`、`decision/*` | 角色体现在输入视图与写入权限，不是不同进程 |
| §3.2 工具与证据契约 | `domain.py`、`tools/base.py` | ActionProposal / ToolObservation / ClaimProposal 字段与校验 |
| §3.3 QueryTask/ToolObservation/DocumentVersion/Claim/Gap/Decision | `domain.py`、`store.py` | 主键与关联；重试沿用任务 ID，改检索语义产生新版本 |
| §4 评分输入与四步核验 | `decision/scoring.py`、`evidence/verifier.py` | 七维、权重、S/L/U、覆盖率 |
| §5 三档与下一动作 | `decision/tiers.py`、`runtime/runner.py`、`evidence/gap.py` | 硬排除优先；关闭只关原机会 |
| §7 上下文/持久状态/权限/中断 | `store.py`、`runtime/runner.py`、`policy.v1.json` | 每轮重建上下文；检查点 + 事务；权限边界 |
| §8.3 验收场景 | `tests/test_acceptance.py` | 逐条可重放 |
| §8.3 报告器字段来源 | `config/report_map.v1.json`、`reporting/report.py` | 八节字段映射；空节"无／不适用" |

参考评审（`Paper_Search_MCP_ARS_Architecture_Review.md`）中可借鉴并已实现的机制：

* MCP 生命周期（initialize → notifications/initialized → tools/list → tools/call）与三层错误分解；
* 「聚合首轮侦察 + 单源精查」的工具路由（`search_papers` / `search_records`）；
* 逐源状态（ok/empty/degraded/blocked/partial），全空且来源健康未知时记 `unknown_empty`；
* 保留来源家族、原始排名与 DOI 版本关系，去重后按独立家族计证据数；
* 有界检索循环、重复来源停止、预算耗尽仍产出带缺口报告；
* 分类/推导与数据执行器分离：研究规则在宿主，连接器可替换。

### 机会画像、候选复判与售前输出

1. `runtime/research_profile.py` 从本机会生成检索提示、方法假设和有出处的锚点。`context_budget.py` 将可用词提供给规划器。完整首查仍由宿主排卡，`runner.py` 在任务落账前检查模型改写。连接器可能按来源再改词，因此审计要同时看任务、分源参数和传输回执。
2. `tools/connectors/bocha.py` 在常规命中之外保留有主体线索的候选。`runtime/candidate_review.py` 只把受限摘要和编号交给模型。模型选中后，`tools/registry.py` 再验证原检索任务、观察、候选与目标 URL 的绑定。回读使用已有预算和名额。模型不可自行指定地址或签发事实。
3. `evidence/financial_tables.py` 和 `evidence/issuer_facts.py` 核对年报封面、母公司本期原表及币种。可确认的单体研发费用只支持购买力 1 档。`evidence/automation_scope.py` 分开处理实验操作、生产自动化、公共培训和检测设施背景，供正式核验和报告线索共用。
4. 发布和独立导出通过 `app._add_presales_views` 在已核对的冻结视图上先构建信息画像，再生成 `reporting/presales.py` 的初评和行动。简报与详报共用确定性展示，Chainlit 沿用发布文件。写作模型和正式评分器都不把初评当成新增证据。研究顺序仅供报告使用，不修改原任务调度。

### 冻结前的七维补证

1. `runtime/gap_search.py` 将两轨的未核维度映射到取证目标、可用卡片与来源。已核方向与原件只在本机会、期限和适用范围内提供检索依据。规划器可建议改词，宿主负责授权。补查模型可见各路线的缺维和来源，原先的硬门优先级及收益成本排序保留。
2. `runtime/lead_review.py` 在本机会已存的合格非论文正文上复用信息摘录。新入口要求主体在同一分句出现，并检查原件位置、卡片来源、判断键、时限和既往复核。论文走原有归属核验。执行方优先，定向复核沿用原额度。通读名额有限时，除优先复核的摘要外，先选此前未定向复核的原件版本。
3. `runtime/semantic_claims.py` 只解析模型可见的连续原句，保留先行主体、极性和强度。独立复核再查引文与原判断的关系。主语或极性未决、复核不可用时，结构化候选不能直接得分。旧版阅读回复仍可用。
4. `runtime/verification_recovery.py` 从同机会的核验原因和未成档事实推导下一步。缺少组合要件时按评分表找待核类别，优先在允许的原件和卡片内复查。回读失败和无候选分别提示检查额度或换原件。已成档、反证零档和冲突不走缺档补救。所有建议都沿用现有调度与请求计数。

## 2. 运行时状态机

### 2.1 研究作业状态（`Opportunity.research_status`）

```text
待澄清 clarify_pending ──> 待执行 queued ──> 执行中 running
        │                        │                 │
        │                        └──> partial      ├──> 待核验 verify_pending
        │                                          ├──> 可补查 recheck_available
        └──────────────────────────────> 已冻结 frozen <── partial
已冻结 ──> 可补查（新原件/新版本时仅重算受影响机会）
```

### 2.2 采购/建设窗口（`Opportunity.window_status`）

```text
未知 ──> 在研 / 意向 / 开放征集 / 截止待结果 ──> 中标 / 终止 / 验收 / 已投运
```

窗口事件来自**已接纳**的 `WIL-PROC-*` 事实（须与本机会 `project_ref` 匹配）以及
`window_willingness_map` 映射的研究/建设类事实（有归属清楚的实验/建设任务 → 在研，
有效正式征集 → 开放征集）。公告中能识别的“截止/开标/提交”日期会写入
`window_deadline`；同日出现相反有效事件时窗口保持待核并写自动审计，不用排序最后一条代替。
终结态只关闭该机会；关闭后若出现新的独立项目号任务证据，自动建子机会
（`parent_opportunity_id`），父机会保持排除、子机会待下一批次研究。

### 2.3 销售分档

由 `decision/tiers.py` 从冻结评分导出：先处理禁联/已核硬排除与关闭窗口，再按
正式总分达到 70 且满足资格、窗口与轨道条件时进优先档。`40 ≤ S < 70` 进待验证档。低于 40 分且评分完整、资格成立时进排除档。缺正式分、资格或窗口未决时保留待验证。
排序依次按总分、最新有效证据发布日、痛点分、合规风险和机会 ID。

## 3. 内层循环（一次机会）

```text
round 0..N:
  1. 组装上下文（机会、阶段、缺口、已试卡、可用卡、预算、已接纳事实摘要）
  2. 规划 → ActionProposal[]（search/read/verify/request_review/finish）
  3. 宿主校验：结构 → 工具/域白名单 → 阶段门 → 预算 → 幂等键
  4. 执行就绪任务（依赖满足、最多 concurrent_tasks 个线程）：连接器 → ToolObservation
  5. 确定性读原件：实时检索命中若没有原件版本，自动生成 read 任务（当前每观察最多 3 条、每轮最多 6 条），
     由来源适配器（OpenAlex/Crossref/HTTP）读取并抽取标题/日期/摘要/作者机构
  6. 阅读：候选事实（回放标注或关键词规则；可选 LLM）。规则读者必须先做实体相关性校验，
     不相关的检索命中不得变成该机会的事实
  7. 核验：四步检查 → Claim(accepted/rejected/gap/conflict) + 理由码
  8. 事务写入：观察 + 原件版本 + 正文 + 证据 + 检查点**同一事务**（技术设计 §7.2）
  9. 冲突检测（同判断键 + 同适用单元 + 时间接近）；窗口事件与截止日；关闭窗口后的子机会
 10. 缺口复核 + 停止条件判定；写检查点
冻结：evaluate → 资格 → 分档 → 缺口 → 快照（evidence_digest + config_digest）
```

停止条件（全部写入 `stop_reason` 并进审计）：

| 条件 | 代码 |
| - | - |
| 规划器返回 finish（无可用卡/结论可复核/人工复核） | `S_REVIEWABLE` / `S_REVIEW_REQUESTED` / `S_NO_NEW_FACT` |
| 连续一轮无新增可用事实 | `S_NO_NEW_FACT` |
| 卡数/请求数/轮次预算耗尽 | `S_BUDGET` / `S_MAX_ROUNDS` |
| 来源访问受限 | `S_ACCESS_BLOCKED` |
| 工具失败且不可重试 | `S_TOOL_FAILED` |
| 同一来源连续空/受限且无新增事实 | `S_REPEAT_SOURCE` |
| 批次墙钟预算到期 | `S_CUTOFF_REACHED` |
| 已核禁联 | `S_BAN_STOP` |
| 本机会窗口终结（中标/终止/验收/投运） | `S_WINDOW_CLOSED` |

当前默认按适用卡分轮首查。学术主机会登记 24 张，产业主机会登记 25 张。关闭全卡策略时，
首轮 6 张卡的额度中预留 2 张给补查。每机会定向补查最多 4 轮、外查 150 次、研究模型 120 次。
全批外查上限 3600 次，最多 2 个并发任务，每段研究 45 分钟。读原件按上游请求计数，详报模型另计。
已有批次沿用冻结配置。

原件与补查选择分三步，均在现有宿主的权限、时间和预算约束内完成。

1. `runtime/read_ranking.py` 对新任务默认用 `rules` 重排普通回读名额。按 Q 卡缺少的具体字段、主体与项目标识、文种和时间窗判断，专用路径仍占原位。显式 `baseline` 保留原序。相同任务有至少两份合格候选时，对标题和摘要按 BM25 和向量名次做 RRF 融合。向量一路取字词、业务概念、可用的本机 E5 余弦中的最大值，只在原有上限内调整位置。
   - `runtime/local_embedding.py` 在首次需要时按指纹加载多语言 E5，通过 CPU 批量推理。首项使用 query 前缀，其余用 passage 前缀，单条最多 512 token。按有效 token 平均池化取得 384 维向量，由排序模块计算余弦。安装脚本与研究进程分离。
   - `runtime/passage_ranking.py` 默认在普通新闻、设施公告、产品手册及其他普通长文的首读中按问题定位七维线索。先扫描整篇分段，再选至多 16 段用本地 E5 比较。保留首段和已选强证据，优先覆盖未命中的维度，按原字符预算取舍，每次打包最多尝试三份文档。按页定位的 PDF、表行、论文、指定段、专项复核和新闻专用路径不参与。无向量或设置 `MCA_PASSAGE_RANKING=off` 时沿用原选段。
   - `runtime/cross_encoder.py` 可在混合重排后细排同一搜索任务的前八个合格候选，仅交换规则优先级、范围、文种和时间等一致的候选位置。开关 `MCA_READ_RERANKER=on` 默认关闭，原文访问限制和计分不受模型分数影响。
   - 搜索时对 S29 试点卡保留有限的同主体待核候选，记录判断依据、主体线索和日期。阅读时按七维正向判断键生成结构化解读，独立复核逐项对照维度要求和全部引文。宿主校验运行、机会、主体及候选一致性，非逐字解读缺少对应复核记录时保留待核。只有明确授权的单句措辞差异可凭独立等价确认通过相应措辞检查，仍须核对金额、单位、时间及组合条件。报告在写作后按机会列出带标记的机器解读、引用状态及人工复核提示。核验后由 `runtime/rejection_audit.py` 分类，明确标记的措辞差异或限定范围内的上下文不足可再次阅读。宿主以运行和机会绑定持久去重键，读取与语义复核仍计入模型预算，失败也保留尝试记录。
2. `runtime/q_review.py` 在已读原件中找缺维的候选段落。复核问题限于卡片登记且适用于 1–3 档的判断键。购买力、意愿和合规额外定位同句归属，跳过不适用的标包、背景和过期窗口。阅读器提议事实后仍走同一核验链。
3. `runtime/evidence_history.py` 按同机会内已完成的检索与关联回读统计成本和新增证据。`runtime/evidence_decision.py` 在允许动作中比较预期缺维收益和请求成本，模型不得扩大候选集。具体计数见 [补查动作估计](CONTRACTS.md#补查动作估计)。

续跑：启动时把低于重试上限的失败任务重新入队，并补读“观察已提交但未产生证据”的原件
（检查点与 `read_at` 标记保证幂等）。

## 4. 证据核验（`evidence/verifier.py`）

四步检查，任一步失败都不进入评分：

1. **原文可定位**：文档存在且正文已保存；`quote` 去空白后能在正文精确命中；`locator` 非空；
   读取层级限制可支持的档位（index/metadata ≤2、abstract ≤3、article_text/full_text ≤5、
   人工转录 ≤4）。
2. **主体/单元/任务对应**：`applicable_unit` 与机会执行单元或主体单位一致；
   集团口径且非背景的事实只允许用于资格类（如集团营收），否则 `R_GROUP_SCOPE_NOT_ALLOWED`；
   集团口径背景事实可入账但不计分（"作用域首先是集团披露"）。
3. **时间**：`publish_date` 必须存在且 ≤ 截止日；项目/背景类 60 个月、其余 36 个月（含端点）。
4. **来源与反证**：来源家族 + 内容指纹判定独立性；同判断键 + 同适用单元 + 发布日相距 ≤24 个月
   的正反两证生成 `Conflict`，相关事实进入 `conflict`。归属或口径无法判断时生成 `gap`，
   交由人工复核。记录 `reviewer/resolution_reason/resolved_at` 后可重算评分。

`validated_anchor = rubric.fact_classes[fact_class].level_hint`；提议锚点不一致时钳制并记
`N_ANCHOR_CLAMPED`。设备表 4/5 档使用**严格门槛**：版本一致、行号存在、该行有文档明示接口
且（5 分）有联合验证证据；只有版本+行号不得评 4 分（实测回归）。

## 5. 评分（`decision/scoring.py`）

* 仅使用 `status=accepted`、同机会、同维度事实；冲突维度不可评。
* 维度锚点从 5 到 0 判定：`fact_classes` 全部命中 + `any_of` 至少一个 + `min_claims`；
  0 档要求反证；集成分按设备表 3/4/5 门槛。
* 七维齐全：`s = Σ(weight × anchor / 5)`，`complete=True`；否则 `l = Σ已证贡献`、
  `u = l + Σ缺项权重`、`coverage = 1 − (u−l)/100`、`s=None`。
* 资格：学术名单“姓名+单位”即可消歧（公开主页是增强证据，不是受理前置）；产业看最近完整财年
  营收 ≥5 亿元人民币（币种/财年/口径可核）。学术进优先名单还要求已核“材料实验/平台任务”类事实
  （`qualification.academic_hard_gate_fact_classes`，业务设计 §2 硬门槛）；只有身份/方向提及进待验证。
* `score_id = make_id("SC", run_id, opportunity_id, evidence_digest)`：同一冻结证据重放得到同一 ID。

业务设计算例（回归测试）：85% 权重有证、`L=63`、缺 15% 意愿 → `U=78`；意愿 3 分 → `72`；1 分 → `66`。

## 6. 冻结、发布与重放

### 原件追查与信息分级

学术 Q02 的 `runtime/original_followup.py` 按同一次索引中的署名、机构译名与方法线索查找原件。
开放记录按题名、DOI、年份和全文标识核对。作者位置不单独证明本人承担了实验。
产业 Q08、Q10 和 Q27 由 `tools/industry_originals.py` 从同机会原件重建候选入口。
`tools/registry.py` 检查对应检索任务的来源、卡片及命中链接，产业公告回读与学术资助号校验各走独立路径。

在研究阶段，`runtime/lead_followup.py` 与 `runner.py` 沿已取得的项目号或报告期安排补查。学术 Q05 在同一优先级内优先不同 DOI 共同提及的编号。按同机会、查询阶段及资助方或校方入口累计不同弱编号的明确空返，达到已有卡片尝试上限后切换或停止相应弱查询。可用命中清除该入口的空返记录。产业 Q13 从发行人年报识别会计年度，利用已登记 S11 追查同期可持续发展披露。新动作继续走既有预算、来源、去重和选择流程。

Q05 还按同批次同机会的任务、观察和传输起止回执重建跨入口计数。资助发布方、校方和依托单位共用一个上限，等于每卡尝试上限乘路线数，默认 6 个不同编号。达到上限时暂停单篇弱编号，保留不同 DOI 重复提及的编号、具名负责人编号和暂停后新增在期论文带来的线索。有效命中清零连续计数，已查空编号仍去重。原有分入口限额独立生效，旧账本缺回执时不推定为空。

学术网站新闻由 `runtime/reading_passages.py` 在既有段数和字符预算内优先选择带单位、具名执行者及材料操作的原文。`context_budget.py` 在总上下文压缩时优先保留这些片段。`react.py` 将实际展示的片段交给 `reading_citations.py` 分别定位主、附引文，排版恢复须返回唯一连续原文和字符位置。执行者检查与后续证据核验仍独立进行。

发布与单独导出在 `app.py` 中先核对冻结视图和原件，再调用 `reporting/information.py`。每个机会分别收集经核对的事实引文、能在归档正文重新定位的待核材料、可用观察中的摘要和原件。双轨选段由 `information_signals.py` 完成。原件读取使用批次内指纹校验，必要的评分原件缺失仍由发布闸门拦截。可选资料不可读时不产生该原件的线索。

信息层以 `InformationProfile` 和 `ReviewLead` 承载各维度等级、加权覆盖、冻结业务状态及人工复核条目。它只供报告、雷达、工作簿和发布指标使用，未核原文在模型撰写完成后追加。不会新增评分事实、开启采购窗口或改变排序。旧快照可在不改动原数据库结构和配置摘要的情况下生成新视图。

`reporting/estimates.py` 从待核材料推导业务档位，`q_radar.py` 核对同机会引用，
`radar.py` 将冻结档位绘成绿线，已核值与合格预估合绘为蓝色虚线。两条线共用 0–5 档刻度。
`review_queue.py` 保留摘录和下一步核实问题。`semantic_evaluation.py` 是独立、默认不联网的评估入口，
只接收经筛选的摘录，不进入常规报告、蓝线或正式决策。

### 取证成本和结果

`reporting/card_activity.py` 从外部检索启动回执核对首查，模拟、预扣和回读分列。
`retrieval_funnel.py` 按机会核对检索观察、原件、实际阅读凭据、可追溯事实和评分引用。
全空观察再区分过滤后为空与未记录过滤。按来源统计时观察可能重叠。主机会用于对象间对照，
整批成本还包括派生机会，独立语义复核和详报写作另计。字段与限制见[数据契约](CONTRACTS.md)。

### 既有冻结和发布约束

* 批次结束先确定最终 `Run.status`（frozen/partial），再写 `Snapshot`（`config_digest` +
  `evidence_digest` + 分档视图 + 计数）；快照不再覆盖批次状态，返回结果、DB、快照三处一致。
* 报告只能从最新快照渲染；渲染前重新计算 `evidence_digest`，不一致即拒绝发布
  （证据在冻结后变化 → 重算受影响机会）。
* 相同冻结证据与规则版本产生相同的分数、分档与排序键。报告按机会分别展示可追溯的冻结档位、加权覆盖率和 Q 卡执行记录。详报中的待核问题由宿主按缺维情况生成，独立于模型撰写的文字。
* 断点续跑：每轮/每任务写检查点；重启后从最后提交状态继续，已入账事实与观察不重复计数
  （任务幂等键 + 事实唯一索引）。
* 审计事件只记录 ID、阶段、工具、参数摘要、证据 ID、理由码、用量、错误与停止原因，
  不记录逐步推理、凭证或个人资料。

## 7. 工具层

| 连接器 | 入口 | 状态 |
| - | - | - |
| `offline` | `fixtures/public_events/*`（meta + text + claims） | 默认，验收与演示用；`offline_only=True` 时所有来源都走它 |
| `openalex` | `https://api.openalex.org/works` | 只读公开 API；403/429/5xx/超时映射为 blocked/degraded |
| `crossref` | `https://api.crossref.org/works` | 同上 |
| `paper_mcp` | 项目内置 MCP 的 `search_papers` 与单源工具 | 使用宿主 Python 按需启动；S31/S32 在线默认启用，逐源记录访问状态 |
| `http_html` | 公开网页只读 | 域白名单 + UA；403/挑战 → blocked |
| 源级 read 路由 | 读原件 | `read_document` 按来源 connector 选择 OpenAlex/Crossref/HTML 适配器，返回带标题/日期/摘要/来源原文的类型化文档 |
| `web_discovery` | 18 个公开入口 + 博查全网发现 | 按来源模板检索，登记域优先，非登记域只作替代线索；命中后自动读正文 |
| `manual` | 无可用自动通道时 | 记为缺口并说明重试条件，不伪造数据，不转人工 |

注册表（`tools/registry.py`）负责：工具/域白名单、阶段门、预算计数、幂等键去重、`degraded`
有界重试、逐源状态合并（ok/empty/partial/degraded/blocked/unknown_empty）、统一
`ToolObservation` 与正文快照。任何连接器异常都不会被折叠成"零命中"。

## 8. 扩展点

* **接新来源**：实现一个 `Connector`（声明 `source_ids`、`capability`、`search/read`），在
  `tools/__init__.py` 注册，并在 `config/sources` 把对应来源的 `connector` 改名。
* **换模型**：实现 `Planner` 协议的 `propose_actions/propose_claims`；`LlmPlanner` 已给出
  OpenAI 兼容实现与降级策略（失败自动回退确定性规划器并写 `llm_fallback` 审计事件，
  不再静默）。
* **换规则**：只改 `config/`（不要改代码），加载器强校验交叉引用；`config_digest` 自动进批次。
* **换存储**：`store.py` 已把 SQL 访问集中；迁移到共享关系库时保持主键与事务语义即可。

## 9. 已知边界与未做项

* 本实现不自动登录需实名/验证码的来源；无法自动取得时记为缺口，不登记人工任务。
* 报告不承诺业务效果：命中率、转化率、覆盖率为待测量指标；开放互联网召回率不可从本仓库样本推出。
* 设备表只含产品册明文能力；严格门槛下集成分 ≥4 需要接口/联合验证证据，当前真实设备表未披露，
  因此真实批次中 ≥4 不可评（这是有意保守，不是回归）。
* 实时学术检索的结果相关性依赖上游索引；宿主增加实体相关性校验，避免把无关命中写成事实，
  但召回质量仍受查询与索引限制（可换模板或来源重试）。
* robots.txt/来源条款自动协商、`Retry-After` 精细退避、跨批次缓存与规则变化后的受影响重算、
  CRM/私域/设备控制/自动触达仍未实现，均不在默认权限内。
* 评估指标（Precision@K、误判率、查漏）需要真实留出集与人工标注；`mca metrics` 只计算冻结账本
  可复核的结构指标（如证据可追溯率），不虚构业务数字。


---

## 10. 第二批：单轮报告产品化改造

在原有确定性六阶段循环之上增加四层，不改变账本事实源：

1. **ContextBudget**（`runtime/context_budget.py`）
   - 规划上下文：实体/机会/缺口/可用卡/已核事实摘要/最近观察/预算；
   - 阅读上下文：按优先级选文档、裁剪正文、保留 `document_id` 与可回链引文；
   - 单轮输入不压缩会话历史，只装配单次请求的工具观察/证据；
   - 确定性 planner 不经过该层。
2. **ReActPlanner**（`runtime/react.py`）
   - 复用 Planner 协议；模型输出仍必须是 `ActionProposal`/`ClaimProposal`；
   - 宿主校验卡号/动作/工具/文档 ID；一次输出修复后回退确定性 planner；
   - 工具错误/空结果进入提示，模型可换来源/换卡或 finish，但宿主保证批次继续。
3. **工具韧性**（`runtime/runner.py`）
   - 单任务有界立即重试；同源连续失败触发来源熔断并跳过后续任务；
   - 失败任务入账为 failed/observation，机会结果为 partial，整批不中断。
4. **报告质量链**（`reporting/analysis.py`、`reporting/publish.py`）
   - `analysis.json`：结论三态（supported/no_formal_score/insufficient_evidence）、
     证据 ID、档位、缺口和限制。
   - `analysis.md`：人可读客观摘要；
   - 发布校验：八节完整、证据 ID 存在、无占位符、分析内部计数/证据一致；
   - `run_journal.jsonl` + `metrics.json`：结构化运行日志与可复核指标。

CLI：`mca run --react`（需 `MCA_LLM_*`）、`mca journal --run-dir ...`；报告生成时自动产出分析/日志/指标并在 manifest 记录 `validation`。

失败/降级：模型不可用→确定性 planner；上下文超限→裁剪并标注；工具失败→重试/换源/熔断/继续；报告校验失败→拒绝发布并列出问题。


---

## 11. 事件总线与终端进度（异步观察层）

### 11.1 事件类型
`mca_harness/events.py` 定义 `EventType(str, Enum)` 固定字符串，覆盖：
批次/机会生命周期、阶段迁移、规划、模型调用、工具调用/错误、观察/读原件、核验/冲突、
窗口/子机会、缺口/评分、报告/留存。`Store.log_event` 对未登记类型直接拒绝，避免拼写漂移；
历史审计事件仍以 SQLite 持久化，事件总线只负责“通知/观察”，不作为事实源。

### 11.2 EventBus
- 同步 `publish`、线程安全订阅/退订、消费者异常隔离；
- `Store.log_event` 在审计事务提交后发布 `Event`；
- 支持后续 UI/daemon/SSE 复用同一事件模型，但当前不引入分布式消息中间件。

### 11.3 StdoutPrinter
- 订阅回调向有界队列提交研究事件，后台线程将决策摘要、原件阅读、工具和核验进展追加到 stderr。模型接收计数按调用保留最新值，在心跳时采样。
- 批次收尾时退订研究事件，按队列顺序显示报告阶段。打印超时由观察层处理，报告生成和 stdout 的最终 JSON 可以继续完成。
- CLI 在交互终端默认开启进度，可用 `--progress` 或 `--no-progress` 显式指定。运行锁在研究和报告发布期间保护同一批次。

### 11.4 异步边界（第四批已落地）
- `runtime/async_runtime.py`：单后台 asyncio loop、`CancellationToken`、超时/取消、关闭清理；
- `tools/async_http.py`：stdlib asyncio HTTP/1.1 客户端，支持 HTTPS、Content-Length/chunked/EOF、
  响应上限、chunk 回调；
- LLM 调用：`LlmPlanner._chat` 通过 AsyncRuntime/AsyncHttpClient，不再使用同步 urllib；取消
  以 `RunCancelled` 传播，不被 planner fallback 吞掉；
- runner：批次/机会/工具/读取边界检查 token，取消写 `S_CANCELLED` 与 `run_cancelled` 事件，
  已提交证据保持不可变；
- 工具连接器：仍同步，但 `BaseConnector` 显式声明 `transport/cancellable/supports_stream/timeout`，
  注册表 capability snapshot 与 Run 记录；迁移前不伪装成可取消；
- 限制：AsyncHttpClient 无代理/重定向/HTTP2；LLM 未启用流式解析；原生 async 工具连接器后续渐进实现。
