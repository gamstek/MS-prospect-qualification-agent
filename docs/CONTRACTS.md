# 实现契约与分工（CONTRACTS）

本文件是并行实现的唯一接口契约。核心层（`mca_harness/{util,errors,domain,config,store}.py` 与
`config/{rubric,thresholds,policy,report_map}.v1.json`、`config/manifest.json`）由 **Lead** 维护，
其他模块只按本文件声明的签名实现，**不要修改核心层文件**。若确实需要新增字段，先给 Lead 发消息。

## 0. 工作方式

- 解释器：`C:\Users\admin\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`
  （已装 openpyxl；`pandas` 版本行为特殊，尽量不用）。
- 仓库根：`E:\材料科学项目`。包：`mca_harness/`。测试：`tests/`，用**标准库 unittest**，不装 pytest。
- 测试不访问网络。所有外部响应通过 fixture 或依赖注入。运行测试示例：
  `python -m unittest tests.test_scoring -v`（在仓库根执行）。
- 除 `openpyxl`（可选）与构建期 `pypdf`（只允许出现在 `scripts/`）外，**只允许标准库**。
- 编码为 UTF-8；中文注释与中文报告标签正常使用；不要格式化或重写他人文件。
- 禁止编造证据：任何 `Claim` 必须能回到 `DocumentVersion` 中可定位的原文；没有原文时只能返回缺口。
- 写文件只写自己任务的范围；`config/manifest.json` 的版本号由 Lead 统一更新。

## 1. 数据模型（`mca_harness/domain.py`，只读使用）

关键记录与不变量：

| 记录 | 关键字段 | 不变量 |
| - | - | - |
| `Run` | `run_id, cutoff_date, cutoff_tz, tracks, material_scope, roster_version, config_digest, config_versions, policy_digest, prompt_version, tool_capability_snapshot, seed, budget, input_digest, status, device_table_version` | 一个批次一份；重放沿用冻结输入 |
| `Entity` | `entity_id, track, canonical_name, aliases, primary_unit, group_name, raw_row_no, identity_status(verified/pending/ambiguous), material_direction, title_label, attrs` | 学术=人；产业=法人/集团；多单位保留别名 |
| `Opportunity` | `opportunity_id, entity_id, execution_unit, experiment_stage, opportunity_type, buyer, project_ref, parent_opportunity_id, stage, site, usage_department, instrument_manager, budget_owner, security_reviewer, research_status, window_status, window_deadline, window_tz` | 一个集团多基地/多标包分别建机会；关闭只关本机会；`stage` 为六阶段机当前阶段；角色字段可空（报告写“待核”）；关闭窗口后的独立项目号证据可建子机会 |
| `QueryTask` | `task_id, card_id, target_gap, tool, sources, params, depends_on, budget_requests, query_version, idempotency_key, status, attempts` | 幂等键含批次+机会+卡号+规范参数+查询版本 |
| `ToolObservation` | `observation_id, task_id, tool, actual_params, status(ObsStatus), per_source, items, document_ids, request_count, latency_ms, retry_count, error, stop_reason` | 观察区分 ok/empty/unknown_empty/partial/degraded/blocked |
| `DocumentVersion` | `document_id, source_id, url, publisher, title, doc_type, source_family, publish_date, event_date, fiscal_year, fetched_at, content_fingerprint, access_level, locator_kind, snapshot_path, text_chars, parent_document_id, related_document_ids, identifiers, raw` | `document_id = make_id("D", run_id, content_fingerprint or url_key)`（内容定址）；`identifiers/raw` 保留上游 DOI/作者机构等溯源信息 |
| `ObservationItem` | `item_id, title, url, publisher, source_id, source_family, publish_date, event_date, doc_type, access_level, snippet, rank, identifiers, raw` | `raw["claims"]` 可携带回放夹具的候选事实 |
| `ClaimProposal` | `judgment_key, dimension, fact, quote, locator, document_id, source_id, support, proposed_anchor, applicable_unit, claim_scope(unit/group/institution), fact_class, device_row, device_version` | 一条只表达一个可核判断 |
| `Claim` | `claim_id, opportunity_id, judgment_key, dimension, fact, quote, locator, document_id, support, claim_scope, applicable_unit, fact_class, status, reason_code, reasons, proposed_anchor, validated_anchor, device_row, device_version, proposer` | `claim_id` 是证据 ID，`validated_anchor` 是证据支持的档位 |
| `DimensionScore` | `dimension, anchor(0..5\|None), claim_ids, fact_classes, notes` | 维度分只有绑定同机会同维度证据才成立 |
| `OpportunityScore` | `dimensions, s, l, u, coverage, complete, tier, rank, reasons, risk, qualification, window_status, evidence_digest, ordering` | 七维齐全才有正式 `s`。缺项时给区间 `l/u`，`s=None` |
| `Conflict` / `Gap` / `Snapshot` / `Checkpoint` / `AuditEvent` | 见 domain.py；`Conflict` 增加 `reviewer/resolution_reason` | 冲突并列原文并支持人工裁决；缺口含建议卡号与优先序 |

`RC` 是理由码常量（`R_*` 驳回/待核、`P_*` 策略、`S_*` 停止）；`REASON_LABELS` 给中文标签。
新增 `S_REPEAT_SOURCE / S_CUTOFF_REACHED / S_BAN_STOP / S_WINDOW_CLOSED` 停止码，
`N_PENDING_OBS_RECOVERED / N_FAILED_TASK_RETRIED / N_WINDOW_DEADLINE / N_FOLLOWUP_OPPORTUNITY /
P_REPORT_PUBLISH_DENIED / P_CLAIM_SUBMIT_DENIED` 叙事码。

## 2. 账本（`mca_harness/store.py`，只读使用）

```python
store = Store(path).connect()           # 目录 = path.parent，正文目录 = <parent>/documents
store.create_run(run); store.get_run(run_id); store.update_run(run); store.set_run_status(run_id, status)
store.save_receipt(run_id, payload); store.get_receipt(run_id)
store.add_entity(e); store.add_entities(es); store.get_entity(entity_id, run_id=None)
store.list_entities(run_id, track=None, status=None)
store.add_opportunity(opp); store.update_opportunity(opp); store.get_opportunity(opp_id, run_id=None)
store.list_opportunities(run_id, track=None, research_status=None)
store.add_task(task); store.update_task(task); store.get_task(task_id, run_id=None)
store.list_tasks(opportunity_id, run_id=None, status=None); store.find_task_by_key(run_id, idem_key)
store.claim_idempotency(run_id, key, kind, ref="", now=None) -> bool   # True=首次占用
store.record_observation(obs, documents=[], texts={doc_id: text}, checkpoint=checkpoint,
                         claims=[])      # 观察+原件+正文+证据+检查点单事务；返回新增 claim 数
store.upsert_document(doc, text=None); store.get_document(doc_id); store.find_document(doc_id)
store.find_documents_by_url(run_id, url); store.find_document_by_fingerprint(run_id, fp)
store.list_documents(run_id); store.get_document_text(doc_id); store.list_document_texts(run_id)
store.add_claim(claim) -> bool; store.add_claims(claims) -> int
store.update_claim(claim); store.get_claim(claim_id, run_id=None); store.find_claim(claim_id, run_id=None)
store.list_claims(opportunity_id, run_id=None, status=None); store.list_claims_by_run(run_id, status=None)
store.add_conflict(c); store.find_conflict(conflict_id, run_id=None)
store.list_conflicts(opportunity_id, run_id=None, status=None)
store.resolve_conflict(run_id, conflict_id, keep_claim_ids=..., reviewer=..., reason=..., now=...)
store.save_score(score); store.get_score(opp_id, run_id=None); store.list_scores(run_id)
store.save_snapshot(snapshot); store.get_snapshot(snapshot_id); store.latest_snapshot(run_id)
store.save_gaps(gaps); store.list_gaps(opportunity_id=None, run_id=None, status="open")
store.save_checkpoint(cp); store.get_last_checkpoint(run_id, opp_id)
store.log_event(run_id, stage, event_type, payload, opportunity_id=..., task_id=..., now=None)
store.list_events(run_id, limit=None)
store.add_budget(run_id, scope_id, counter, amount) -> new_value; store.budget_used(run_id, scope_id=None)
store.next_seq(run_id, kind, scope) -> int
store.counts(run_id); store.evidence_digest(run_id); store.integrity_check()
store.unread_observations(run_id, opp_id)        # 已提交但未产生证据的观察（续跑补读）
store.mark_observation_read(run_id, obs_id, now=...)
store.reset_failed_tasks(run_id, opp_id, max_attempts=2)
store.list_observations(run_id, opportunity_id=None); store.next_opportunity_seq(run_id, entity_id)
```

`record_observation` 在**同一事务**内写观察、文档、正文、claim 与检查点；`add_claim(s)` 与
`record_observation(claims=...)` 对 `(run_id, opportunity_id, judgment_key, document_id, quote)`
幂等；观察插入对 `(run_id, observation_id)` 幂等。入库正文在写盘前会做 PII 脱敏。
`unread_observations` 只返回没有 `read_at` 且其文档未被任何 claim 引用的观察，供续跑补读。

## 3. 配置（`mca_harness/config.py`）

`config.load_config(root, device_table_path=None, require_device_table=False) -> Config`。
`Config` 暴露：`cards/sources/rubric/thresholds/policy/playbooks/scenarios/report_map/device_table/digest/versions`；
`thresholds` 新增 `window_willingness_map`（研究/建设事实→窗口）、`qualification.academic_hard_gate_fact_classes`
（优先名单学术硬门槛）、`budgets.read_tasks_per_observation/round`；`rubric` 新增 INT-L1–L4 与 PAIN-TS-* 键。
`card(id)`, `source(id)`, `cards_for(track, stage=None)`, `judgment_key(key)`, `enabled_sources()`,
`tool_capability_snapshot()`, `device_row(model)`。

加载器会强校验：Q01–Q26 与基线来源编号（S01–S28 中保留的 22 个）齐全；卡号引用的来源/判断键存在；
两轨权重各和为 100；七维各有 0–5 锚点；锚点/判断键引用的 `fact_class` 已登记且维度一致；playbook
与场景引用的卡号存在。
**所以内容作者必须保留全部 26 个卡号与基线来源 ID；S06/S12/S13/S17/S23/S26 已因官方访问限制移除，
不得再加回卡片引用。**

### 3.1 `config/cards/cards.v1.json`（任务 A1 拥有）

```json
{"version": "2.0.0", "cards": [{
  "card_id": "Q02", "task": "机制与实物边界", "track": "academic|industry|both",
  "source_ids": ["S03","S04"],
  "query_templates": {"zh": "“{姓名}” {材料词} 高通量／组合材料／材料基因组／主动学习",
                      "en": "{author} + {material} + (high-throughput screening OR combinatorial library OR active learning)"},
  "expected_facts": ["实际实验承担方", "独立实物样品数", "仪器归属"],
  "misjudgments": ["模拟、DFT、虚拟筛选、外部代测"],
  "judgment_keys": ["DIR-PARTIAL","DIR-MATERIAL-TASK","DIR-BATCH-HINT"],
  "stages": ["planning","executing"],
  "priority": 2, "max_results": 10, "target_gap": "方向与实物边界",
  "stop_conditions": ["连续一轮无新增可用事实","触及访问限制","结论已可复核"],
  "requires_fields": ["entity.canonical_name"]
}]}
```

基线卡 Q01–Q26 对应 V2 §3.6，当前补查卡扩展至 Q30。`query_templates` 使用 `str.format` 模板。可选的 `source_queries` 用已在本卡声明的 S 编号作为键，为该来源提供单独的查询模板。常用占位符包括 `{name} {legal_name} {unit} {site} {material} {direction} {project_ref} {project_title} {buyer} {doi} {instrument} {sample}`。
`track` 用 `both` 表示两轨共用，`judgment_keys` 取 `config/rubric.v1.json` 已登记的键。

### 3.2 `config/sources/sources.v1.json`（任务 A1 拥有）

```json
{"version": "2.0.0", "sources": [{
  "source_id": "S03", "name": "OpenAlex 检索说明", "url": "https://api.openalex.org/works",
  "connector": "openalex|crossref|paper_mcp|http_json|http_html|web_discovery|bocha|manual|offline",
  "access": "api|public_web|manual|licensed",
  "access_level": "full_text|article_text|abstract|index|metadata",
  "supports": {"entities": ["work","author"], "filters": ["from_publication_date","year"],
               "pagination": "cursor|page|none", "fields": ["doi","title","abstract","authorships","publication_date"],
               "per_source_limit": 100},
  "doc_types": ["paper"], "enabled_by_default": true,
  "notes": "自动访问需遵守站点条款与速率；只有已适配来源进入可调用集合。"
}]}
```
基线编号（S01–S28 中保留的 22 个）全部保留，名称与 URL 基本沿用 V2 §3.6 索引；其余实现来源使用
独立编号登记；`connector` 决定工具层用哪个适配器。接入新来源的步骤见 `docs/SOURCE_ACTIVATION.md`。

### 3.3 `config/playbooks/{academic,industry}.v1.json`（任务 A2 拥有）

```json
{"version": "1.0.0", "track": "academic",
 "stages": [{"stage_id": "intake", "name": "受理与归属",
             "entry_conditions": ["合法名单、材料范围与研究截止日已给定"],
             "outputs": ["批次回执","已确认主体","待澄清项"],
             "allowed_cards": [], "exit_conditions": ["数量闭合"]}],
 "first_round": ["Q01","Q02","Q03","Q04","Q05"],
 "targeted_rounds": ["Q06","Q07"],
 "handoff_fields": ["对象","执行单元","机会","目标判断","已试卡号","缺口","预期证据","停止原因"],
 "hard_gates": ["身份可消歧且有材料实验、平台服务或在建实验任务"],
 "exclusion_rules": ["明确禁联","已证实本机会不属范围","该标包已终结"],
 "stop_conditions": ["连续一轮无新增可用事实","预算耗尽","结论已可复核"]}
```
阶段至少覆盖：`intake, planning, executing, verifying, freezing`（`stage_id` 必须用这些值）。
`first_round` 建议 ≤ 5 张卡，`targeted_rounds` 为补查候选卡。

### 3.4 `config/scenarios.v1.json`（任务 A2 拥有）

```json
{"version": "1.0.0", "scenarios": [{
  "scenario_id": "SC17", "name": "电池正负极与固态电解质", "material_direction": "电池正负极与固态电解质",
  "first_pass_checks": ["先核实物样品数、制样和测试通道占用"],
  "phase1_config": "可评估条码、制样/进样、XRD 物相、性能数据关联，再考虑闭环选点",
  "change_criteria": ["电化学通道占满或样品需受控环境，增加 XRD 可能无助于周转"],
  "cards": ["Q17"]}]}
```
SC17–SC23 对应 V2 §6 七类材料场景原文。

### 3.5 `config/device_table/ciqtek_v2026_04.json`（任务 A2 拥有）

来源：`「国仪量子」产品全册20260424.pdf`（86 页，版本号 V-2026.04）。**只允许写文档明示的能力**；
接口、SDK、授权、数据部署、已验证联接等未明示项必须留空并记 `待核`，禁止由品牌/标准名补推。

```json
{"version": "V-2026.04", "vendor": "国仪量子技术（合肥）股份有限公司",
 "source_document": "「国仪量子」产品全册20260424.pdf", "published_date": "2026-04-24",
 "documented_only": true, "notes": "…",
 "rows": [{"row_no": 12, "product_line": "X 射线衍射仪系列", "model": "XRD5000",
           "product_name": "多晶 X 射线衍射仪",
           "sample_forms": ["多晶粉末样品"], "carriers": [], "interfaces": [],
           "software": [], "deployment": [], "limitations": ["界面/接口/数据部署文档未披露，待核"],
           "capabilities": ["自动化多晶 XRD（文档明示）","自动狭缝、Phi 轴自动旋转台（文档明示）"],
           "page": "56-58", "source_ref": "产品全册 p56-58", "verified_links": [],
           "interface_verified": false, "notes": "接口能力未获文档支持，不得按标准名补推"}]}
```
至少覆盖：自旋共振（CAN、EPR 系列）、量子传感（NV 系列）、电子显微（SEM/DB/HEM/TH）、
气体吸附（Climber/SiCOPE/V-Sorb/H-Sorb/F-Sorb/G-DenPyc）、XRD5000、微弱信号（Melab/ASG/TDC/AWG）。
`row_no` 唯一且连续；每行必须有 `page` 或 `source_ref`。

## 4. 工具层（任务 B 拥有：`mca_harness/tools/**`）

### 4.1 数据结构（`tools/base.py`）

```python
@dataclass(frozen=True)
class SourceStatus:
    source_id: str; status: str; count: int = 0; error: str | None = None
    limited: bool = False; latency_ms: int = 0

@dataclass
class SearchRequest:
    query: str; track: str = "both"; sources: tuple[str, ...] = ()
    max_results: int = 10; year: str = ""; filters: dict = field(default_factory=dict)
    entity: dict = field(default_factory=dict); opportunity: dict = field(default_factory=dict)
    offline_only: bool = False

@dataclass
class ReadRequest:
    url: str = ""; document_ref: str = ""; fixture_id: str = ""
    expected_type: str = "html"; max_chars: int = 20000; source_id: str = ""

@dataclass
class ToolDocument:
    document: DocumentVersion; text: str = ""

@dataclass
class ToolResult:
    tool: str; status: ObsStatus; items: list[ObservationItem] = field(default_factory=list)
    per_source: dict[str, SourceStatus] = field(default_factory=dict)
    documents: list[ToolDocument] = field(default_factory=list)
    request: dict = field(default_factory=dict); error: str | None = None
    latency_ms: int = 0; request_count: int = 1; stop_reason: str | None = None

@dataclass
class ExecutionResult:
    observation: ToolObservation
    documents: tuple[DocumentVersion, ...]
    texts: dict[str, str]      # document_id -> 正文
```

`ObservationItem.raw["claims"]` 可携带回放夹具的候选事实（list[dict]，字段同 `ClaimProposal`），
供运行时阅读角色转成 `ClaimProposal`；`raw` 其他键自由。

### 4.2 连接器（`tools/connectors/*.py`）

```python
class Connector(Protocol):
    name: str                       # tool 名：search_papers / search_records / read_document
    source_ids: tuple[str, ...]     # 支持的 S 编号
    def capability(self) -> dict: ...
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult: ...
    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult: ...
```
`ConnectorContext` 至少含：`config, policy, store, now, run_id, offline_only`。

必须实现：
- `offline.py`：读取 `fixtures/public_events/<event_id>/meta.json + text.txt`，按 `keywords/title/entities`
  匹配 query，返回 `ToolResult(status=ok/empty, items, documents=[ToolDocument])`；`meta.json` 里的
  `claims` 放进 `item.raw["claims"]`。完全离线，测试主要靠它。匹配顺序：先按 `request.sources` 过滤
  夹具（`meta.source_id ∈ sources`），再按主体 token（同一机构名/别名、项目号或标包号优先）门控，
  避免用通用技术词把无关主体的记录带进来；`offline_only=True` 时所有来源都路由到此连接器。
- `openalex.py`：`GET https://api.openalex.org/works`，`search`/`per_page`/`filter=from_publication_date`；
  解析 DOI、标题、摘要（`abstract_inverted_index` 重建）、作者、机构、`publication_date`、`type`；
  `status` 映射：有记录 ok；明确 0 条 empty；HTTP 429/5xx/超时 degraded；403/验证码 blocked。
- `crossref.py`：`GET https://api.crossref.org/works`，`query`/`rows`/`filter=from-pub-date`。
- `paper_mcp.py`：包装 `McpStdioClient` 调用内置或显式配置的 MCP `search_papers` 与单源工具；
  客户端未配置时返回 `blocked` 且 `stop_reason="MCP_NOT_CONFIGURED"`，不得抛未处理异常。
- `http_html.py`：只读公开页，设置 UA、超时、域白名单；403/挑战 → blocked，200 无正文 → unknown_empty。
- `manual.py`：无可用自动通道时返回 `blocked` + 缺口与重试条件（`stop_reason="MANUAL_ONLY"` 为兼容
  既有报告保留），不伪造命中，也不把“等待人工”写成结论。
- `bocha.py`：公开入口的自动发现适配器；按来源 `query_template`/`query_hints` 检索，登记域优先，
  非登记域仅作替代线索，命中后交给 `read_document`。

### 4.3 注册表（`tools/registry.py`）

```python
class ToolRegistry:
    def __init__(self, config, policy, store, connectors: dict[str, Connector], *,
                 offline_only: bool = False, sleep=time.sleep)
    def capability_snapshot(self) -> dict
    def tool_names(self) -> list[str]
    def resolve_tool(self, card_id: str, sources: tuple[str, ...]) -> str
        # 学术类来源(openalex/crossref/paper_mcp) -> "search_papers"，其余 -> "search_records"
    def execute(self, task: QueryTask, opportunity, entity, *, now: str | None = None) -> ExecutionResult
```
`execute` 必须完成：动作白名单/工具白名单/域白名单校验（`PolicyDenied`→记录 blocked 观察）、
`store.claim_idempotency` 去重（重复任务返回 `TaskStatus.DEDUPED` 的观察）、预算预扣
（`store.charge_tool_request`，超预算返回 `P_BUDGET_EXHAUSTED`）、
按来源分派连接器、`degraded` 有界重试一次并计数、合并结果与 `per_source`、生成
`ToolObservation`（`observation_id=make_id("TO", run_id, task.task_id, 序号)`）、返回 `ExecutionResult`。
不得把连接器异常折叠成空结果：异常必须体现为 `degraded/blocked`。

线上执行用 `upstream_request_started` 回执校准每次来源调用的 `request_count`，Q 卡首查按同一机会的传输回执复算。预扣通过 `reservation_id` 关联发送，确认未发送时返还预算，并记 `tool_request_released`。本地搜索名额拒绝用 `SEARCH_ADMISSION_DENIED`。服务商级暂停要求该服务商的同一请求具有传输起始记录和 HTTP 401 或 403 响应，站点回读的拒绝仅归该站点。`actual_params.fixture_requests` 记录离线夹具请求，报告单列。旧账本已有的传输起始记录可用于复算发出数。

#### 补查动作估计

开启 `budgets.evidence_history_ranking` 时，同一机会内按工具、Q 卡、来源组合、补查类型及阶段统计已完成的尝试。记有实际请求成本的尝试数为 A、首次取得可追溯新原件的尝试数为 R、其中首次独立核成维度 d 的尝试数为 H(d)。一条尝试含检索及其关联回读。摘要、重复内容或缓存复用不产生新原件收益，模拟和未完成核验的链路不校准该估计。

* 取件因子为 `(R+1)/(A+1)`，给定取件的维度因子为 `(H(d)+2)/(R+2)`。按待核维度去重，累加二者乘积与对应权重的乘积，再按预计请求数比较效率。无历史时采用目标缺维的权重上限。估计成本不得低于计划成本。
* `estimate_basis` 区分 `target_ceiling` 与 `smoothed_route`。有历史时可审计尝试数、请求数、回读数、各维命中及两个因子。没有取得原件时条件因子不作为观测值上报。这些是排序参数，不能解释为成交概率、实际费用或正式评分。

#### 原件补查、表格选段与实验负荷核验

* 仅无指定项目或标包的学术主研究机会可发起 Q02 的 `paper_archive_title`。已走 S39 出版方入口的论文须为相同 DOI 的单份摘要或明确的 `PUBLISHER_PAPER_UNAVAILABLE`。索引补查也可依据同次检索的机构译名与唯一作者行，或符合条件的同单位署名记录生成精确题名候选。回读须有唯一开放记录、同题名、同 DOI、同年且在截止日内、合法 PMCID 和对应全文地址。已有正文、重复任务、拒访和熔断不触发重复尝试。模型在允许动作内选择，宿主按既有预算及权限检查。
* 学者论文补查中，方法术语和唯一作者位次可影响原件优先级。位次线索只给一次补查机会。机构译名不能借用其他作者的单位，实验分工须单独核对。指导、合作和本人动手不能相互推定。
* Q13 的 S11 同期披露检索优先使用年报明示的正式题名。证券代码、发行人、报告年度、披露日期和报告文种均须匹配。官网和专项披露的简称必须有同机会的披露出处。Q08、Q10 和 Q27 的 `industry_original` 在检索与回读时都从本机会已读的可核原件重建路由，回读仅准许对应卡片和来源实际命中的链接。行业 Q27 不能套用学术项目号校验，学术资助追查仍保留编号和发布方约束。
* `select_passages` 在原候选、段数和字符上限内优先保留一组完整表头及相应行，要求连续表格或紧邻且同名的明确续表。利润表的减项可带中英文冒号。合并和母公司口径分开，项目表须有明确项目名。问题同时追问投入比例与研发费用时优先选直接比例行，可保留费用上下文，不换算比例。段落引用和页码保持独立，缺表头、预算不足或关键行断裂时沿用已有选段。
* `verify_claim` 对痛点的支持和反证均检查生产数据。单有生产指标或将生产数值拼接进实验结论时返回 `GAP`、`R_REVIEW_REQUIRED` 和 `PAIN_PRODUCTION_CAPACITY`。该标记随复核记录保留，即便表头未进入引文也按 L0 处理。独立成立的实验记录按原规则核验。重新发布已有快照不会追改冻结档位。

### 4.4 MCP 客户端（`tools/mcp_client.py`）

```python
@dataclass
class McpToolInfo: name: str; description: str = ""; input_schema: dict = field(default_factory=dict)
@dataclass
class McpCallResult: ok: bool; payload: dict | None = None; error: str | None = None
    # error_layer: "jsonrpc" | "tool" | "business" | "transport" | ""
    error_layer: str = ""

class McpStdioClient:
    def __init__(self, command: list[str], *, env: dict | None = None, cwd: str | None = None,
                 timeout: float = 30.0)
    def __enter__(self); def __exit__(...)
    def start(self) -> None
    def initialize(self, protocol_version="2025-11-25") -> dict
    def list_tools(self) -> list[McpToolInfo]
    def call_tool(self, name: str, arguments: dict) -> McpCallResult
    def close(self) -> None
```
实现 `initialize → notifications/initialized → tools/list / tools/call` 的 stdio JSON-RPC；
按 MCP 规范区分三层错误（JSON-RPC error、`result.isError`、业务对象内 `errors`），
解析 `result.structuredContent.result` 与 `result.content[0].text`；忽略通知与未知 id；超时终止进程。
在线默认用宿主 Python 启动 `mca_harness.tools.paper_mcp_server`。该服务通过标准库实现 stdio，提供
OpenAlex、Crossref、arXiv 与 Google Scholar 的单源和聚合检索。默认探针验证项目内置服务。
离线协议测试使用 `fixtures/mcp/mock_server.py`，内置服务也用真实子进程验证握手、工具发现与错误分层。

### 4.5 文件读取（`tools/reader.py`）

```python
class DocumentReader:
    def __init__(self, policy, *, offline_only: bool = False)
    def read(self, request: ReadRequest, ctx) -> ToolResult
```
HTML 用 `html.parser` 抽正文段落（去脚本/样式，保留标题），JSON 直接序列化，
纯文本原样；返回 `DocumentVersion`（`content_fingerprint=sha256(正文)`，`snapshot_path` 为空，
`access_level` 按来源声明）。PDF 仅在检测到可选 `pypdf` 时抽文字，否则 `metadata` 层级并注明。

## 5. 证据核验与决策（任务 C 拥有：`mca_harness/evidence/**`、`decision/**`）

### 5.1 独立性（`evidence/independence.py`）

```python
def source_family_key(doc: DocumentVersion) -> str
def same_event(a: DocumentVersion, b: DocumentVersion) -> bool
def independent_source_count(claims, documents) -> int
```
匹配 `source_family`、`content_fingerprint` 或转载和镜像的标题及发布者可识别同一原始事件。
同一论文的预印本、索引与单位新闻归到同一原件。人工转录保留原事件的出处，独立来源数按原件统计。

### 5.2 核验器（`evidence/verifier.py`）

```python
@dataclass
class VerifyContext:
    run_id: str; cutoff: date; config: Config; store: Store
    opportunity: Opportunity; entity: Entity
    documents: Mapping[str, DocumentVersion]
    texts: Mapping[str, str]

def claim_id_for(store, run_id, opportunity_id) -> str          # next_seq -> C-...-0001
def verify_claim(proposal: ClaimProposal, ctx: VerifyContext, *, now: str | None = None) -> ClaimDecision
def verify_batch(proposals, ctx, *, now=None) -> list[ClaimDecision]
def detect_conflicts(opportunity_id, claims, documents, *, run_id, now=None) -> list[Conflict]
def qualification(opportunity, entity, claims, config) -> dict
```
四步核验（技术设计 §4.2）：
1. **原文可定位**：文档存在、正文已保存、`quote` 非空且长度 ≥ `thresholds.report.min_quote_chars`、
   规范空白后可在正文中精确命中、`locator` 非空。读取层级按 `thresholds.access_levels.anchor_caps`
   限制可支持的档位（index/metadata≤2、abstract≤3、article_text/full_text≤5、manual_transcription≤4），
   超出时给出 `R_ACCESS_LEVEL_INSUFFICIENT`。
2. **主体/单元/任务对应**：`applicable_unit` 与机会执行单元或主体单位一致；`claim_scope=="group"`
   且 `support!="background"` 时只允许用于 `purchase.group_revenue` 等资格信息，其他维度一律
   `R_GROUP_SCOPE_NOT_ALLOWED`；**集团口径的背景事实（`support=="background"`）可登记、不参与计分**，
   正是技术设计要求的"作用域首先是集团披露"；判断键的 `scope` 与 `claim_scope` 必须相容。
3. **时间**：`publish_date` 必须存在且 ≤ 截止日；按 `fact_class` 取窗口（项目/背景类 60 个月，
   其余 36 个月）；区分 `event_date/publish_date`；未来日期拒绝。
4. **来源与反证**：记录来源家族与独立性键；`support=rebuttal` 仅允许 0 档反证；同键正反两证并存 →
   `detect_conflicts` 生成 `Conflict` 并把相关 claim 置 `conflict`；`R_REVIEW_REQUIRED` 用于
   归属/口径无法判断的条目（状态 `gap`，不进评分）。

**窗口事件**：`fact_class == "willingness.procurement_event"` 的判断键（`WIL-PROC-*`）只用于更新机会
`window_status`，不参与计分；映射见 `thresholds.window_event_map`。有效性由运行时据"同机会、同一项目/标包、
生效时间不晚于截止日"的最新已接纳事件确定；`awarded/terminated/accepted/operational` 只关闭**本机会**。

窗口截止日以同一项目或标包的已核公告引文为据。较新公告中的日期优先，同日矛盾需复核。
批次研究截止日超过有效日期时，窗口进入“截止待结果”并记录 `S_WINDOW_DEADLINE`。截止当日优先核对时刻和时区。

`validated_anchor` 以 `rubric.fact_classes[fact_class].level_hint` 为准；`proposed_anchor` 不符时
不驳回，但在 `reasons` 记 `N_ANCHOR_CLAMPED`。`fact_class` 未登记该维度 → `R_FACT_CLASS_MISMATCH`。
集成分 4/5 需要 `device_row/device_version` 与 `config.device_table` 匹配（版本一致、行号存在），
否则 `R_DEVICE_TABLE_REQUIRED` / `R_DEVICE_ROW_MISSING`。

### 5.3 评分（`decision/scoring.py`）

```python
def aggregate_dimension(dimension, claims, config, *, device_table=None) -> DimensionScore
def evaluate_opportunity(opportunity, claims, documents, config, *, now=None,
                         entity=None) -> OpportunityScore
def evaluate_run(opportunities, claims_by_opp, documents, config, *, now=None,
                 entities=None) -> dict[str, OpportunityScore]
def qualification_gate(opportunity, entity, claims, config) -> dict   # {"status": "pass|fail|pending", "reasons": [...], "revenue": ...}
```
算法（必须与 V2 §4 一致）：
- 使用 `status==accepted` 且属于同机会、同维度的 claim。`conflict` 维度待裁决后再评分。
- 维度锚点从 5→0 依次判断，锚点 `a` 成立需：`a>=1` 时 `fact_classes` 全部有证据，
  `any_of` 至少一个（若有），去重后 claim 数 ≥ `min_claims`；`a==0` 需 `requires_rebuttal` 且存在反证；
  `device_table_level` 门槛按 5.2。最高成立锚点即维度分；没有任何锚点成立 → `None`（缺证）。
- 计分：`contribution = weight * anchor / 5`；七维齐全 `s=Σ`，`coverage=1.0`，`complete=True`；
  否则 `l=Σ已证贡献`，`u=l+Σ缺项权重`，`coverage=1-(u-l)/100`，`s=None`。
- 旧账本里的 `confidence` 只用于校验其原始证据摘要。当前证据、维度与机会记录以已核事实、锚点和具体缺口表达证据边界。
- 资格：学术看 `identity_status` 或 `DIR-IDENTITY` 证据；产业看 `entity.attrs` 的营收（含
  `revenue_cny_100m/revenue_currency/fiscal_year/revenue_scope`）或 `purchase.group_revenue` 证据，
  门槛取 `thresholds.qualification`；不足以判断 → `pending`。
- `evidence_digest` 为该机会 accepted claim 的 content hash；`score_id=make_id("SC", run_id, opportunity_id, evidence_digest)`。

### 5.4 分档与排序（`decision/tiers.py`）

```python
def tier_for(score, opportunity, claims, config, *, cutoff=None) -> Tier
def rank_scores(scores, opportunities, config, *, cutoff=None) -> list[OpportunityScore]
def ordering_keys(score, config, *, opportunity=None, cutoff=None) -> tuple
```
先处理禁联、硬排除、终结窗口和资格失败。缺正式总分、存在未决冲突或窗口待核的机会进待验证。
正式总分 `s>=70` 且资格、窗口和轨道条件具备时进优先档。`40<=s<70` 进待验证档。`s<40` 且评分完整、资格成立时进排除档。
采购窗口已过期、处于截止当日或截止待结果时列待验证，硬排除优先适用。
顺序依次为总分、最近有效证据发布日、痛点分、合规风险。优先档前四项相同时比较临近截止日，最后用机会 ID 稳定显示顺序。
无正式分者排本档末尾，`rank=None`。

### 5.5 缺口（`evidence/gap.py`）

```python
def build_gaps(opportunity, score, claims, config, *, run_id) -> list[Gap]
# score 允许为 None（首轮/部分完成时）；priority 使用本轨权重计算
def suggested_cards(gap, config, track) -> list[str]
def priority_for(gap, config) -> float
```
缺维度、资格未决、窗口未核、未解决冲突、设备表缺失（集成 ≥4 时）和人工复核事项进入补证队列。
`priority` 建议取 `weight * 10 + 固定维度顺序`，`suggested_cards` 从
playbook/targeted_rounds 与卡的 `judgment_keys` 里取，最多 2 张。

## 6. 导入与报告（任务 D 拥有：`mca_harness/ingest.py`、`reporting/**`）

### 6.1 导入（`ingest.py`）

```python
@dataclass
class SamplingConfig:
    enabled: bool = True; threshold: int = 100; first_check: int = 20
    low_publicity_quota: int = 4; seed: int = 20261125

@dataclass
class IngestResult:
    receipt: dict
    entities: list[Entity]
    opportunities: list[Opportunity]
    clarify_rows: list[dict]
    unsupported_rows: list[dict]
    duplicate_rows: list[dict]
    not_sampled: list[str]
    warnings: list[str]

def ingest_workbook(path, *, run: Run, config, track: str,
                    sampling: SamplingConfig | None = None) -> IngestResult
def ingest_text(text: str, *, run: Run, config, track: str,
                sampling: SamplingConfig | None = None) -> IngestResult
def detect_track(path) -> str | None   # 学术表 / 企业表 / 混合
```

上面的 `SamplingConfig` 展示底层无配置时的兼容值。新批次 `app.create_run` 使用实际加载的
`thresholds.batch`，当前为 150/20/4。未传 `cutoff` 时在受理时按上海日期确定，显式日期与已保存批次沿用原值。

规则：
- 学术表识别 `材料领域院士/大杰青/大长江/大千人` 工作表（表头行含“姓名”，列含单位/研究领域/称号/来源；
  也接受 `materials_talent_roster*.xlsx` 的单表），每人 `Entity(track=academic)`；
  `entity_id=E-ACA-00001` 顺序号；`attrs` 保留年龄、出生年、入选年、研究方向、单位口径、主/补充来源、核验状态。
- 企业表识别含“企业全称”表头的工作表，每行 `Entity(track=industry)`；`entity_id=E-IND-00001`；
  `attrs` 保留主方向、细分方向、代表产品、关联方向、所在地、证券代码、
  `revenue_cny_100m`、`revenue_currency`、`fiscal_year`、`revenue_scope`（“合并”=group，“单体”=entity）、
  规模依据、材料进展依据。
- 去重：学术在规范姓名和单位相同的行中按核验状态、主页及资料完整度选代表行。产业按规范企业全称合并。
  去重行写入 `duplicate_rows`（记录原行号）。
- 同名不同单位时，出生年齐全且各不相同的学者分别受理，符合原有条件的多单位记录合并。
  其余候选按已给单位、核验状态、主页及资料完整度排序，字段相同时按名单顺序取首位。
  其余行记录于 `duplicate_rows`，附选择原因与选中行号。
- 缺姓名或名单标注“存疑”的行进入 `clarify_rows`。
  含“供应商/合作客户/对标”等字样的工作表进入 `unsupported_rows`。
- 回执闭合：`raw_rows == valid_entities + len(duplicate_rows) + len(clarify_rows) + len(unsupported_rows)`
  （`receipt["closure_ok"]`）。`raw_rows` 只数数据行（跳过标题/说明行）。
- 批次合并时按输入组和组内 ID 重编号，避免同轨多个输入的机会误挂。使用对象上限时，批次回执的
  `valid_entities` 只计保留对象，上式右侧再加 `limited_out_rows`（省略时为 0）。保留对象分为
  首轮入选和未抽中两组。已建初始机会的对象集合须与入选集合一致。上限外和未抽中对象均未评估。
- 抽样：有效对象 > `threshold` 时按 `track × 主方向` 分层、固定种子与对象 ID 排序抽取 `first_check` 个，
  其中至少 `low_publicity_quota` 个来自“公开度低”（输入缺来源/营收/依据）的对象；
  未抽中写 `not_sampled`（未评估）。`receipt` 记录各层总数、抽检数、未覆盖原因。
- 机会：每个被抽中的对象建 1 条初始机会（`execution_unit` 取单位/集团名，`experiment_stage="待定位"`，
  `opportunity_type="research_task"`，`window_status="unknown"`，
  `opportunity_id=O-ACA-00001-01`）。待澄清对象不建机会。

### 6.2 报告（`reporting/report.py`）

默认发布两份 Markdown。`summary.md` 说明评估意见、主要依据、业务含义与后续推进条件。`report.md` 展开评估范围、
执行归属、建设与采购条件、实验室需求及试点可行性。两版均以业务语言说明证据适用范围，审批和实证条件随判断列出。
报告标题下的雷达图按机会生成，Markdown 通过相对路径引用同目录 PNG。保留历史图片标记、文件名格式和 `q_radar_N` 工件键供 Chainlit 识别。详细报告生成失败时，已校验的简洁版可随图件一同发布。

* 绿色评分层的轴长采用同机会冻结维度的 0–5 档。引用须完整、通过原件追溯并符合维度、主体及适用性检查。已核反证的 0 档计入覆盖，冲突、缺证、追溯不全留空，不推算较低档。只有相邻已核轴用绿线连接，七轴齐全才填绿色。已核覆盖率为可展示档位对应的本轨权重之和，图件不改写冻结记录。
* 蓝色虚线按七维顺序闭合。蓝绿两线和网格均使用固定平方根刻度 `r = R × √(档位 / 5)`，只画 1、3、5 三圈参考线，保留全部档位和原数值。蓝线包含可展示的已核值。若同机会另有依据能补缺或提高档位，蓝色空心点单列该预估。已核反证固定为 0，未决冲突不估分。缺估处在中心和第一刻度之间折返，不画点、不计零。表中预估显示横线，七维都缺估时省略蓝线。面积不用于计算覆盖率。
* `reporting/estimates.py` 对本机会可回查条目逐句匹配冻结规则的判断键、必需事实类别、可选类别和时效。一个档位须由同一句独立支持，不跨引文或行拼接，不累计条数。信息等级只控制可用性。检索摘录与日期不明的材料至多支持 1 档，论文摘要至多 2 档，过期、未来、元数据、独立范围和缺少定位的条目不产生预估。引用中的模型提议值不参与。已截止或关闭的原采购窗口不据此推高意愿，有必需模块的集成维度不靠线索补档，集成 4–5 档仅沿用已核值。
* 每维保留最高成立的新增预估及其来源，相同档位沿用原有材料顺序。详报在复核段落优先展示该条目。工作簿和 CSV 在同一行追加「线索预估档位（待核）」与「预估依据」，计分状态仍为未计分。未估分的材料继续留在复核队列。评分、资格、排序、窗口和正式覆盖率均不读取该值。
* 卡片支持统计要求原件与问题的判断键匹配，每轴同卡计一次。跨卡取得的评分可在图上显示，不补记其他卡的首查或支持。首查按同机会、同卡任务的外部传输启动回执去重，文档回读与本地复核不能代替首查。仅有旧覆盖事件时标明历史口径，模拟另列。
* 雷达图“依据 / 待查”按同机会、同维已核档位的 `claim_ids` 去重计数。每条引用均须通过原件与范围检查，反证 0 档同样保留依据数。缺档时列出该维待查主题，冲突时提示核对冲突。仅有回读、没有可核对首查记录时，图中标明缺少回执，报告保留逐卡明细。
* 学术摘录中出现另一具名课题组时，后续省略主语的材料也按原主体切换处理，待目标重新具名后恢复。含试样或样品的逐件手动操作可作为待核工作量线索，单独出现最多预估痛点 1 档。仪器或设备购置费按金额与归属核对购买力，意愿需要独立的采购或建设表述。
* 信息等级位于独立栏。信息覆盖为同机会各维中最高信息等级大于 L0 的维数和对应权重之和。独立范围不回填主机会。缺少信息视图的旧调用只能标示已核点。正式评分、信息等级和 Q 卡回执分别统计。简报、详报、Chainlit 预览与历史导入直接引用报告 PNG，前端不重新计算图形。已保存的历史附件不自动重绘。
* 详细版列出本机会未形成评分的内部待核问题。已核 0 档不重复提问，冲突单列核对范围与日期，主体有歧义时只提示消歧。已排除、窗口终结、截止待结果或已过期的机会不生成这份清单。该步骤不调用模型、不发出联系请求。
相关原文由正文链接访问，已定位的 PDF 可跳至对应页。
发布前通过 `traceability_check` 与归档原文校验核对结论及原件，完整引文和评分依据可从 `analysis.json`、工作簿及账本回查。
重出旧批次时，原分轨 Markdown 和 `analysis.md` 转入批次的 `.mca-report-history/`。

详报写作器初始化后，在 `reports_rendered` 或 `reports_failed` 的 `detailed_report_generation`
中记录本次生成的服务商、模型与启动次数 `calls`，含重试和定向修复，独立于研究模型预算。
未初始化或旧版失败记录可缺此字段。计数不代表服务商确认的 Token 消耗或费用。

下列技术报告函数仍按 `config/report_map.v1.json` 渲染供调用方复核的八节视图。

```python
def render_track_report(*, run: Run, receipt: dict, entities, opportunities, claims, documents,
                        scores: dict[str, OpportunityScore], gaps, conflicts, observations, tasks,
                        config, track: str, generated_at: str) -> str
def render_summary(*, run, receipt, scores, config) -> str
def traceability_check(*, scores, claims, documents, config) -> list[str]   # 返回问题列表，空=通过
```
输出中文 Markdown，严格八节（标题与 `config/report_map.v1.json` 一致）；每节只读传入的冻结视图；
某节无数据时写“无／不适用”及原因；所有分数/结论必须带 `claim_id`/`document_id`；推断写“假设/待验证”；
不得输出模型逐步推理。`traceability_check` 在渲染前运行，发现无法回溯的分数/结论要报错（`ContractError`）。

#### 信息层与正式评分的边界

`build_information_profiles` 按批次、实体和机会校验引用归属，基于已校验原件及成功或部分成功的观察生成只读队列。未来发布的材料不纳入。日期未知或超期的旧线索标注时效，冲突与反证说明方向。仅凭标题、工具失败或无法定位的模型断言不能补维度。合作方、异地项目、标包或执行单位归属未核的材料可另列。

| 信息等级 | 成立条件 |
| --- | --- |
| L0 | 未取得可用线索。用于提醒复查的纯生产产能表不产生痛点信息覆盖。 |
| L1 | 有可定位的相关原文或检索摘要。包括待核流程、历史资料、冲突和可回查的论文资助编号。 |
| L2 | 经核对的间接材料，如已接纳的正文背景、弱档和摘要依据。 |
| L3 | 同范围且时效合格、可追溯的正文或全文，有已经核验的直接档位，包含已核反证。 |
| L4 | 同判断键、同正反方向、规范化事实相同的 L3 记录，由至少两个来源家族和两个独立原件事件支持。 |
| L5 | L4 正向事实被本维正式评分引用，冻结机会为优先档，评分完整、三步通过且窗口处于在研、意向或开放征集。 |

发布的 `metrics.json` 以 `information_profiles` 按机会记录 `levels`、`covered_dimensions`、`coverage_percent`（0–100）、`review_rows`（含独立范围）、`separate_rows` 和 `maturity`。没有新增评分字段。简报每个范围择一条，详报每范围每维择要，保留未计分标记。单条引文可能关联多个维度，工作表行数不等于独立来源数。

#### 检索漏斗与独立语义试验

`metrics.json.retrieval_funnel` 版本 1 只读冻结视图。`primary` 只收无父机会的记录，`all` 包括派生机会。各含 `totals` 和 `by_source`。按输入顺序从 1 编号的 `opportunities` 含 `primary`、`auditable`、`first_probe`、`totals` 和 `by_card_source`。分来源和分卡明细省略零值，无法归属的记录使用 `unknown`。旧回执缺少传输审计时结合 `auditable` 判读。

* 在单个机会内按外部传输启动的请求编号去重，预扣、释放、模拟、本地复用单列。观察按观察编号去重。`hit_observations + empty_only_searches + inconclusive_searches = search_observations`。有候选优先，其余只有各已发来源处理后均报空才计入全空。`empty_searches`、`failed_searches`、`unknown_searches` 按各来源结果打标，可能重叠。分来源数不能直接相加替代总数。
* 汇总中 `empty_only_searches = filtered_empty_searches + empty_without_filter_record`。正数过滤计数或非空驳回明细证明发生过过滤。没有记录时保留未知，不能推断供应商原始返回数。`relevance_filtered_items` 汇总真实检索观察中已记录的过滤条次，含最终有命中的观察。历史明细可能截断，不按明细长度回填。多来源统一回执不逐源分摊这三项。
* `text_cards` 为可验证正文和摘要涉及卡片的并集。原件按机会和文档编号去重，含复用和模拟，来源取原件登记值。模型已读须有同任务、同观察、成功且未回退的阅读完成事件及该文档的段落凭据，缺少凭据记为未知。`traceable_facts` 排除背景，`cited_facts` 还要求同机会、同维有档引用。明确复核卡优先，多个可能卡无法区分时不猜测。跨机会统计按机会相加。
* `reporting.semantic_trial` 独立于报告与正式评分。仅向 `build_semantic_trial` 提供脱敏、已通过来源检查的同机会画像，按维度至多选 4 条。`evaluate_semantic_trial` 接受固定 JSON 应答，逐一核对批次对应的试验标识、档位、原句与证据编号。跨句仅限一条摘录中相邻且明确回指同一队列或系统的两句。反证、冲突、越范围和无依据的档位不能覆盖已核判断。解释、疑点和下一步均待人工核实。演示不连接真实模型或账本。
* `reporting.semantic_evaluation.evaluate_semantic_once` 仅处理预先脱敏且已核对出处的试验输入。省略客户端只筛选，注入固定回复记为模拟。真实请求须显式调用 `create_semantic_client` 并指定 `allow_network=True`，同一客户端内每个批次机会最多一次，不自动修复或重试。跨进程去重和总预算由宿主控制。没有可用候选不发送。通过清洗的连续原句须保留相同档位支持和原画像索引，重复引用、跨维引用、改写原句或越档均拒绝。输出不含引文或模型原答。`requests.started` 统计进入 HTTP 发送的尝试，`responded` 含收到 HTTP 错误状态的请求，`simulated` 不计真实用量。禁止把候选筛选通过率或模型采纳率解释为准确率。

### 6.3 工作簿（`reporting/workbook.py`）

```python
def export_workbook(path, *, run, receipt, entities, opportunities, claims, documents, scores,
                    gaps, observations, tasks, config, information_profiles=None) -> str
def export_csv_dir(dir_path, *, run, receipt, entities, opportunities, claims, documents, scores,
                   gaps, observations, tasks, config, information_profiles=None) -> list[str]
```
优先 openpyxl；缺失时退回 CSV 目录（每个工作表一个 CSV）并在返回/日志中说明。
工作表与列按 `config/report_map.v1.json` 的 `workbook.sheets`；数值列用数字类型，
日期用 `YYYY-MM-DD` 文本，空值留空；不得写入公式（防外部内容当公式执行）。
有复核行时，在原配置的工作表后追加「人工复核」。按机会列出执行单位、范围、冻结引用状态、维度、等级、来源、日期、位置、摘录、疑点、下一步、已知来源链接及可用的追溯编号。Excel 和 CSV 沿用同一组数据，外部文本另做公式前缀转义。旧调用不传画像时保持既有表结构。

### 售前初评、检索改写和候选复判

- `build_presales_assessments(run, config, views, *, traceable)` 按机会 ID 返回 `PresalesAssessment`。从同批次的实体、机会、评分、已核原件、观察和信息画像派生，拒绝串用其他主体或机会的档位。未取得可核出处的线索不得进入估值。旧快照不回填新字段。
- `metrics.json` 的 `presales_assessments` 只含每机会的派生数值和状态。覆盖为百分数，`verified_weight` 表示已核，`available_weight` 包括可补空的估值，`information_weight` 表示信息覆盖。未达门槛的 `match_strength`、未齐七维的 `verified_total`、无法稳定判定的 `business_tier` 均为空。另有 `lower`、`upper`、`scope_verified`、`compliance`、`window`、`action`、`research_order`、`representative`。指标文件不写线索原文或链接。研究顺序按轨从 1 开始，停止项为空，不覆盖 `OpportunityScore.rank`。
- `export_workbook` 和 `export_csv_dir` 接受可选 `presales_assessments` 映射，有记录时附「售前初评与行动」表。独立导出与发布使用相同快照、原件核对和初评逻辑。
- 同一规划轮中，`available_cards` 逐卡声明 `search_mode` 和 `proposal_params`。必查卡改词只填 `query`，旧卡补查需含 `query`、`sources` 和 `revisit_basis`，受保护的首轮作者检索留给宿主。
- 必查卡的 `sources` 缺省、为空或与原清单一致但顺序不同均沿用宿主清单。只允许附带与宿主同类型、同值的 `filters`、`year` 和 `max_results`。改变工具、增减或重复来源、改动其他参数时回退。词序和中文短语内空格可变，但须能按本卡词表和同机会画像完整、无歧义地解释，并通过主体和任务约束。
- 完整首查中的 `query_sanitized` 事件以 `kind=rewrite_gate` 记录卡、模式、原因、词来源和 `normalizations`。三个 SHA-256 字段 `suggested_sha256`、`accepted_query_sha256`、`task_query_sha256` 分别对应模型建议、通过审查的改词和最终任务词。未采纳时没有采纳指纹，旧事件允许缺少新字段。按任务和来源联查 `upstream_request_started`、`actual_params.source_queries` 与 `discovery_routes`。没有来源最终词时只报告任务采用情况。
- 学术网站正文的主、附引文分别定位。优先逐字匹配，排版恢复仅允许模型折行、汉字间空白和保留词边界的水平空白差异。只接受实际送达片段中唯一的原文位置，同一位置重复展示按一次计。返回原件连续字符和从 1 开始的正文坐标，不跨原件或原文行拼接。对 `DIR-MATERIAL-TASK` 拒绝明确指向他人操作的引文，排版恢复的主引文还须明确目标人或团队。摘要、论文和带专用定位的表格沿用原路径。
- Q05 的 `evidence_followup_result` 在跨入口暂停时记录 `status=paused`、`reason=q05_cross_route_empty`、`consecutive_empty_projects`、`empty_threshold` 和 `paused_projects`。最后一项是本次候选生成中暂停的不同编号数，反复生成候选时不得累加推算节约的请求数。只按同批次、同机会、实际发送成功且观察明确为空的不同编号累计，跨入口、重试和恢复不重复计数。有效命中重置连续计数。
- S29 试点限产业 Q08、Q27 和学术 Q27。候选放在 `actual_params.semantic_read_candidates`，不写常规命中。`semantic_review` 的 `kind=candidate_review` 记录候选编号、模型锚定任务、结果或回退原因和选中回读任务。每机会最多一批五项、一次模型请求和一份额外原件。按锚定任务和选中任务的模型、外查传输开始事件核实用量。没有模型、无可用额度或返回不合规均保留常规路径。

## 7. 运行时与 CLI（Lead 拥有，供参考）

- `runtime/planner.py`：`Planner` 协议 + `HeuristicPlanner`（确定性，读 `item.raw["claims"]` 与关键词规则）
  + `LlmPlanner`（可选，OpenAI 兼容端点，环境变量 `MCA_LLM_BASE_URL/MCA_LLM_API_KEY/MCA_LLM_MODEL`）。
- `runtime/policy.py`：权限、预算、阶段门、动作校验。
- `runtime/runner.py`：外层阶段机（受理→归属→编排→执行→核验→缺口→冻结→报告），
  每机会检查点、幂等、预算、停止条件、审计事件。
- `cli.py`：`doctor / ingest / run / resume / report / export / accept / mcp-probe / fixtures`。

### 7.1 可选的规划、阅读和补证字段

- 规划输入的 `gap_search.targets` 逐项给出维度、目标、查询词和可选卡片来源。可以因预算裁剪而缺省。来源模板仍可能替换查询词。
- 阅读输出可使用 `semantic_claims`。每项包含 `document_id`、`judgment_key`、`fact`、`citations`、`attribution`、`subject`、`subject_citation`、`polarity`、`strength` 和 `missing_conditions`。主引文在前，主体引文编号从 1 开始。切断否定或条件的换行不构成句界。结构化候选和传统 `claims` 中同文档、同判断键的重合引文按结构化判断处理。
- 独立复核返回支持时，`assessment` 还须确认归属、极性、强度和全部引文编号。只有条件完整的直接事实才可申请相应档位。缺少组合条件可另交独立低档事实。模型输出不直接填写已核分。
- 复核事件可附 `saved_lead`，其中 `start` 和 `end` 为原文从 1 开始的闭区间。未获可用支持时可附 `recovery_action`，仅针对单一维度时附 `recovery_dimension`。缺口事件可附 `recovery_actions`，按维度记录动作。旧事件缺字段时保持原路径。动作是补证建议，不是已执行回执。

## 8. Fixture 格式（Lead 创建公共记录；各任务自建测试夹具）

`fixtures/public_events/<event_id>/`：

```json
// meta.json
{"event_id": "PE-BTBU-2025-02-06", "source_id": "S08",
 "url": "https://www.btbu.edu.cn/...", "publisher": "北京工商大学",
 "title": "大型仪器设备共享中心 XRD 试运行通知", "doc_type": "facility_notice",
 "publish_date": "2025-02-06", "event_date": "2025-02-10",
 "access_level": "full_text", "source_family": "btbu:facility-center:xrd",
 "language": "zh", "locator_kind": "paragraph", "fetched_at": "2026-11-25T06:00:00Z",
 "http_status": 200, "keywords": ["北京工商大学","XRD","共享中心","试运行"],
 "entities": [{"name": "北京工商大学", "role": "publisher"}],
 "related_event_ids": [], "notes": "...", "claims_file": "claims.json", "text_file": "text.txt"}
```
`claims.json`：`[{"judgment_key":"WIL-TASK","dimension":"willingness","fact":"…","quote":"…（必须在 text.txt 中）",
"locator":"p3","proposed_anchor":3,"applicable_unit":"北京工商大学大型仪器设备共享中心","claim_scope":"unit",
"fact_class":"willingness.owned_task","support":"support","device_row":null,"device_version":null}]`

验收场景夹具放 `fixtures/acceptance/<case>/`（任务 B/C/D 各自需要时自建，不得改动 Lead 的公共记录）。

## 9. 测试要求

- 每个任务提供 `tests/test_<module>.py`（unittest），覆盖：正常路径、边界、失败状态、幂等/重放（适用时）。
- 测试必须完全离线、确定性、可重复；不得依赖时钟或随机（需要时注入固定 `now/seed`）。
- 运行：`python -m unittest discover -s tests -v`。交付时报告各测试文件用例数。
- 不要修改其他任务的测试文件；不要为了让测试通过而放宽契约。

## 10. 完成标准

- 自己范围内代码通过 `python -m compileall` 与全部相关 unittest。
- 对外接口签名与本文件一致；异常用 `mca_harness.errors` 中的类型。
- 在最终消息中列明：修改/新增文件、用例数、发现的契约歧义与处理、未完成项。

## 11. 实现状态（交付时）

本契约在实现中被完整执行，以下为交付时的偏差记录与补充约定：

- **规则快照**：`app.create_run` 会把 `config/` 的 JSON 复制到 `runs/<run_id>/config_snapshot/`，
  `_open_run` 优先加载该快照并核对 `config_digest`；后续修改 `config/` 不会改变已冻结批次的评分与报告。
- **采购机会优先**：`HeuristicPlanner` 对 `project_ref` 非空或 `opportunity_type="procurement"`
  的机会优先使用 Q15/Q14/Q16；窗口事件必须与 `project_ref` 匹配才关闭本机会，同机构其他标包的事件
  记为 `background`（`N_WINDOW_UNMATCHED_SCOPE`）。
- **预算**：`thresholds.budgets` 定为每机会 24 次请求、批次 1200 次；预算预检在执行与占用幂等键之前，
  不足时返回 `blocked` + `P_BUDGET_EXHAUSTED`，不产生部分请求。
- **读取层级上限**：`thresholds.access_levels.anchor_caps`（index/metadata≤2、abstract≤3、
  article_text/full_text≤5、manual_transcription≤4）由 verifier 执行。
- **缺口权重**：`build_gaps` 按机会所在轨道的七维权重排序补证，同权重按维度表顺序。
- **报告**：§3.4 增加“支持/反证/背景”列；§6 按材料方向关键词映射 SC17–SC23；空节统一“无／不适用”。
- **测试**：全仓 `python -m unittest discover -s tests -t .`，验收映射见
  `docs/ACCEPTANCE.md`，设计条目追溯见 `docs/TRACEABILITY.md`。


---

## 10. 第二批报告产品化契约（2026-11-25）

### 10.1 新增模块与接口
| 模块 | 接口 |
|---|---|
| `runtime/context_budget.py` | `ContextBudget.from_config(config)`；`pack_planning_context(ctx, budget)`；`pack_reading_context(ctx, budget)`；`clip_text` / `estimate_tokens` |
| `runtime/react.py` | `ReActPlanner(config, llm, fallback=...)`；复用 `PlanningContext/ReadingContext`；输出仍为 `ActionProposal[]` / `ClaimProposal[]`；失败回退 `HeuristicPlanner` |
| `reporting/analysis.py` | `build_analysis(...)`、`validate_analysis(...)`、`render_analysis_markdown(analysis)`；只读视图，不访问网络/时钟 |
| `reporting/publish.py` | `validate_report_text(...)`、`validate_summary_text(...)`、`build_journal(rows)`、`journal_jsonl(...)` |

### 10.2 新增配置
`thresholds.context`：`max_chars/max_documents/max_document_chars/max_observations/max_observation_chars/max_known_facts/max_gap_items`；
`thresholds.agent`：`react_enabled=true（默认）/ max_actions_per_round / repair_attempts`；
`thresholds.tool_resilience`：`max_attempts / circuit_breaker_failures`。

### 10.3 新增 CLI 与报告产物
- `mca run --react`：强制 ReAct；默认由 `thresholds.agent.react_enabled=true` 开启；`--no-react` 关闭并回退启发式；未配置模型时默认批处理自动回退，显式 `--react` 报错；
- `mca journal --run-dir <dir> [--out path]`：导出 `run_journal.jsonl`；
- `generate_reports` 新增：`reports/analysis.json`、`reports/analysis.md`、`reports/run_journal.jsonl`、`reports/metrics.json`；manifest 增加 `validation`（八节/证据/分析状态）。
- `analysis.json` 的 `evidence_ids` 只能引用 accepted claims；发布前由 `validate_analysis` + `validate_report_text` 双重校验。

### 10.4 失败语义
模型输出非法 → 修复一次 → 确定性 planner；模型异常 → 直接回退；
工具异常 → 有界重试 → 来源熔断 → 任务 failed，机会 partial；
报告校验失败 → `ContractError`，禁止发布；日志/分析文件保留以便排查。


### 10.5 `.env` 与 LLM 凭证
- `mca_harness/env.py`：`parse_dotenv(text)`、`load_dotenv(path=None, override=False)`、`llm_credentials()`；
- CLI `main()` 启动时自动加载 cwd 或仓库根 `.env`（`MCA_ENV_FILE` 可指定路径）；已存在的系统环境变量优先；
- 仅 CLI 入口加载，测试/嵌入宿主不会自动读取本地凭证；
- 托管 base URL 且 `MCA_LLM_API_KEY` 为空时视为不可用（默认批处理回退并审计；`MCA_LLM_ALLOW_NO_KEY=1` 或 localhost 例外）；
- `.env` 已加入 `.gitignore`；模板 `.env.example`；`doctor.llm` 只报告 base/model/key 是否设置，不回显 Key。


### 11. 事件与终端进度契约（第三批）

- `mca_harness/events.py`
  - `EventType(str, Enum)`：固定事件名；`EventType.coerce(value)` 未知名称抛 `ValueError`；
  - `Event`：frozen dataclass，字段 `event_id/run_id/stage/event_type/payload/created_at/opportunity_id/task_id`；
  - `EventBus.subscribe(handler)->unsubscribe`、`publish(Event|Mapping)->Event`、`close()`；消费者异常隔离。
- `mca_harness/printer.py`
  - `StdoutPrinter(bus, stream=None, include_all=False)`；后台线程 + 有界队列；
  - `format_event(event)->str` 为纯格式化，便于单测/复用；不输出 prompt/CoT/凭证。
- `Store.log_event(run_id, stage, event_type, payload, ...)`
  - `event_type` 必须是 `EventType` 或其字符串值；先写 audit 表，再发布到 `store.event_bus`；
  - 外部观察者失败不得影响持久化/研究循环。
- `app.run_batch(..., event_bus=None)`：可注入事件总线；CLI 的 `--progress` 创建/挂载 Printer。
- 新增事件：`MODEL_CALL_STARTED/FINISHED`、`TOOL_CALL_STARTED`。
- 依赖取舍：核心运行时仍 stdlib-only；不引入 Pydantic 作为事件总线依赖；如后续增加 HTTP/SSE
  接口，可在传输层用 Pydantic 校验同一 `EventType`/Event payload。


### 12. 异步运行时/取消/能力声明契约（第四批）

- `runtime/async_runtime.py`
  - `CancellationToken.cancel(reason)` / `.cancelled` / `.check()`；
  - `RunCancelled(reason)`：宿主取消，区别于工具错误；
  - `AsyncRuntime.start/close/submit(coro,timeout,token)/run(...)`：后台 loop，同步调用方轮询取消。
- `tools/async_http.py`
  - `AsyncHttpClient.post_json/get/request`；超时、token、`on_chunk` 回调、响应大小上限；
  - 错误：`AsyncHttpError(status/url/body)`、`TimeoutError`、`RunCancelled`；
  - 不支持代理/重定向/HTTP2，调用方不得假设。
- `runtime/planner.py`
  - `LlmConfig` 从环境变量读取 `MCA_LLM_TIMEOUT / MAX_TOKENS / TEMPERATURE / TOP_P / MAX_RESPONSE_BYTES`；
  - `_chat` payload 固定 `stream=false`，带 `max_tokens/temperature` 与可选 `top_p`；
  - `llm-benchmark`：`probe_models(config, models, runs)` 按合法 JSON 的中位延迟推荐最快模型；
  - `LlmPlanner.set_model_call_hook(hook)`：每次真实 `_chat` 前调用；hook 抛 `ModelBudgetExceeded` 时不回退；
  - 模型调用预算必须按真实 HTTP 调用计，不得按轮次估算；`LlmPlanner._chat` 使用 AsyncRuntime，保留同步签名便于测试；
  - `close()` 关闭后台 loop；`cancel(reason)` 取消当前调用；
  - `RunCancelled` 必须向上传播，禁止被 fallback 吞掉。
- `runtime/runner.py`
  - `ResearchRunner(cancel_token=...)`；批次/机会/任务/读取边界检查；停止码 `S_CANCELLED`；
  - 已提交观察/证据/事务不回滚；取消事件 `run_cancelled/model_call_cancelled`。
- `tools/connectors/base.py`
  - 能力字段：`transport`（sync/async）、`cancellable`、`supports_stream`、`timeout`；
  - 注册表 `capability_snapshot()` 与 `Run.tool_capability_snapshot["runtime"]` 必须真实反映。
- `app.doctor().llm`：`transport=async_stdlib`、`cancellable=true`、`supports_stream=false`、timeout。
