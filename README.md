# 材料领域潜在商业客户发掘 Agent（MCA Harness）

面向材料科学仪器与自主实验室售前研究团队的**宿主控制型证据研究与客户评估系统**。系统基于公开资料，按**学术**与**产业**双轨自动执行检索、回读、核验与七维评分，输出可回溯原件的候选分档、七维雷达图、结构化工作簿与人工复核清单。

[业务设计 V2](<docs/材料领域潜在商业客户发掘 Agent 设计方案 V2.md>) · [技术设计](<docs/材料客户发掘 Agent 与 Harness 技术设计.md>) · [架构与实现](docs/ARCHITECTURE.md) · [数据契约](docs/CONTRACTS.md) · [修改记录](docs/MODIFICATION-RECORD.md)

---

## 核心特性

- **双轨研究与硬边界约束**：支持学术（学者 / 课题组 / 实验平台）与产业（法人 / 基地 / 研发中试 / 质控项目）分轨研究；严格区分检索失败、缺证、反证与窗口关闭，禁止跨人、跨基地、跨标包拼接补分。
- **宿主控制的 ReAct 调度**：模型负责规划、阅读与语义判断，宿主（Harness）掌握阶段门、来源白名单、去重幂等、请求预算与确定性核验；默认原生调度，学术轨提供可选 LangGraph 试点。
- **混合检索与本机语义排序**：内置 30 张 Q 卡与 36 个登记来源（含自带论文检索 MCP），支持检索相关性过滤、低收益换路、边缘候选复判、本机多语言 **E5 向量混合重排（RRF）**、长文分块语义选段及可选 **mMARCO 跨编码器精排**。
- **七维语义复核与人工决定权**：七个评分维度共 44 个正向判断键全面接入独立语义复核与拒绝补救；简报、详报与工作簿统一展示原文摘录、系统解读、定位及人工复核声明，机器评分仅供售前筛选。
- **可审计的 SQLite 证据账本**：每个批次独立持久化对象、机会、任务、观察、原文快照、事实、缺口与冻结评分；支持断点续跑（`--resume`）、离线冻结回放与单独重发报告。

---

## 系统架构

系统采用 **Agent（推理/阅读/复核）+ Harness（编排/核验/账本/发布）** 分层架构。模型提出动作与语义解读，宿主执行确定性准入、证据核验、评分冻结与发布校验。

```mermaid
flowchart LR
    subgraph Entry["入口层"]
        CLI["CLI / Run-Agent.ps1"]
        Web["Chainlit 本地界面"]
    end

    subgraph Runtime["宿主控制调度 runtime/"]
        Runner["ResearchRunner<br/>原生 ReAct / LangGraph 试点"]
        Policy["阶段门 / 白名单 / 预算 / 幂等"]
        Plan["画像规划 / 缺口补查 / 低收益换路"]
        Rank["本机 E5 混合重排 + 长文选段<br/>可选 mMARCO 跨编码器精排"]
    end

    subgraph Tools["检索与读取 tools/"]
        Reg["来源注册表（36 来源）"]
        MCP["论文检索 MCP / 学术索引"]
        WebSrc["网页发现 / 公告 / 年报 / 附件读取"]
    end

    subgraph Verify["阅读、语义复核与核验"]
        Read["阅读器（结构化引文提取）"]
        Sem["独立语义复核（七维 44 键）<br/>+ 拒绝补救"]
        HostV["宿主确定性核验 evidence/<br/>引文 / 主体 / 时效 / 边界降级"]
    end

    subgraph Ledger["账本、评分与交付"]
        DB[("SQLite 证据账本<br/>+ 规则/原文快照")]
        Score["三步业务判断 + 七维评分 decision/"]
        Out["简报 / 详报 / 七维雷达图<br/>Excel 工作簿 / 人工复核声明"]
    end

    CLI --> Runner
    Web --> Runner
    Runner <--> Policy
    Runner <--> Plan
    Runner --> Reg
    Reg --> MCP & WebSrc
    MCP & WebSrc --> Rank --> Read --> Sem --> HostV
    HostV --> DB
    DB --> Score --> Out
    DB -.->|"缺口与回执反馈"| Plan
```

### 核心模块职责

| 模块 | 路径 | 职责 |
| --- | --- | --- |
| 应用入口与装配 | [`mca_harness/app.py`](mca_harness/app.py)、[`cli.py`](mca_harness/cli.py)、[`chainlit_app.py`](mca_harness/chainlit_app.py) | 名单导入、截止日与规则快照初始化、CLI/浏览器统一调度及报告发布 |
| 运行编排与排序 | [`mca_harness/runtime/`](mca_harness/runtime/) | ReAct 循环、研究画像、缺口补查、边缘复判、本机 E5/mMARCO 排序、长文选段与拒绝补救 |
| 检索连接器与读取 | [`mca_harness/tools/`](mca_harness/tools/) | 36 个来源连接器、自带论文检索 MCP、历史论文复用、网页/PDF/财报正文解析 |
| 证据核验 | [`mca_harness/evidence/`](mca_harness/evidence/) | 引文定位、主体归属、时效与财报表头核验、生产自动化边界降级、独立来源家族去重 |
| 业务判断与评分 | [`mca_harness/decision/`](mca_harness/decision/) | 学术/产业三步判断（信息→意愿→需求）、窗口状态机、七维评分、资格门槛与销售分档 |
| 账本与报告交付 | [`mca_harness/store.py`](mca_harness/store.py)、[`mca_harness/reporting/`](mca_harness/reporting/) | SQLite 事务账本、售前初评与行动队列、七维雷达图、简报/详报渲染及发布校验 |

---

## 双轨业务流与七维评分

两条轨道均围绕**① 主体与实验信息 → ② 自主实验室建设意愿 → ③ 实际需求与试点条件**推进，并在同一机会上计算七维加权评分（满权 100）：

| 维度 | 核验核心 | 学术权重 | 企业权重 |
| --- | --- | ---: | ---: |
| 方向契合度 | 本人/团队或基地实际承担的材料体系、方法与实物任务 | 20 | 15 |
| 痛点强度 | 制样、排队、测量、复测或放行中的实际瓶颈与负荷 | 25 | 25 |
| 购买力 | 可归属的科研/设备经费、获批状态与预算归口 | 10 | 15 |
| 自动化与数字化基础 | 在用实验设备、控制脚本、LIMS 与数据回传能力 | 10 | 10 |
| 意愿与紧迫度 | 具名建设、改造、试点或采购动作及有效窗口 | 20 | 15 |
| 集成可行性 | 样品、载具、接口对接与实验室数据接入条件 | 10 | 10 |
| 合规与数据安全 | 数据权属、访问许可、审计与部署安全边界 | 5 | 10 |

- **模板规模**：系统共登记 **30 张 Q 卡**与 **36 个 S 来源**；主机会默认全卡首查（学术 24 张、产业 25 张）。详细逐卡映射见 [`config/cards/cards.v1.json`](config/cards/cards.v1.json) 与 [`config/rubric.v1.json`](config/rubric.v1.json)。
- **雷达图与售前初评**：七维雷达图并列展示**绿色实线（已核冻结档位）**与**蓝色虚线（单条原句规则预估，空心点待核）**，采用平方根刻度（标示 1/3/5 圈），已核反证 0 档标于中心；预估不改变正式评分与排序。
- **人工复核声明**：所有经七维语义复核产生的已计分或待核项，在 `summary.md`、`report.md` 及 `candidates.xlsx`「人工复核」表中均附原文摘录、系统解读、定位与复核要点，供业务人员最终决定采纳、退回或补证。

---

## 项目结构

```text
.
├── config/                 # 版本化业务规则（Q 卡、来源、双轨手册、评分表、阈值、策略）
├── docs/                   # 业务设计 V2、技术设计、架构说明、数据契约、来源与修改记录
├── fixtures/               # 离线脱敏样例与回放清单
├── mca_harness/            # 核心 Python 包（runtime / tools / evidence / decision / reporting）
├── scripts/                # 本机嵌入/精排模型下载器、数据与试验脚本
├── tests/                  # 标准库 unittest 离线回归测试集
├── Run-Agent.ps1           # Windows 单对象快速启动脚本
├── Run-Chainlit.ps1        # Windows 本地浏览器界面启动脚本
└── .env.example            # 环境变量配置模板
```

**单个批次目录（`runs/<run_id>/`）产出**：
- `ledger.sqlite` / `config_snapshot/` / `documents/`：证据账本、冻结规则快照与原文快照
- `reports/summary.md` / `reports/report.md` / `reports/q-radar-*.png`：简洁版、详细版与七维雷达图
- `reports/analysis.json` / `reports/candidates.xlsx`：结构化结论与人工复核工作簿
- `reports/metrics.json` / `reports/run_journal.jsonl` / `reports/manifest.json`：检索漏斗指标、事件日志与发布清单

---

<a id="1-快速开始"></a>

## 快速开始

### 1. 环境准备（Python 3.10+）

以下示例在项目根目录使用 Windows PowerShell 执行：

```powershell
python -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -e '.[dev]'
& $py -m mca_harness doctor
```

### 2. 无 API 离线冒烟运行

使用内置固定样例回放，不触发外网或模型调用：

```powershell
$runId = 'R-DEMO-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
$batch = & $py -m mca_harness ingest --input '.\fixtures\demo_industry.csv' --track industry --cutoff 2026-11-25 --run-id $runId | ConvertFrom-Json
& $py -m mca_harness run --run-dir $batch.run_dir --no-react --no-mcp --no-report --progress
& $py -m mca_harness metrics --run-dir $batch.run_dir
& $py -m mca_harness export --run-dir $batch.run_dir --out (Join-Path $batch.run_dir 'review.xlsx')
```

### 3. 在线检索与报告发布

复制 [`.env.example`](.env.example) 为 `.env` 并填入 `MCA_LLM_API_KEY`（及按需配置 `BOCHA_API_KEY` 等）：

```powershell
# 命令行分步执行（检索与详报发布解耦）
$live = & $py -m mca_harness ingest --text '万华化学集团股份有限公司' --track industry | ConvertFrom-Json
& $py -m mca_harness run --run-dir $live.run_dir --live --no-report --progress
& $py -m mca_harness report --run-dir $live.run_dir

# 或使用一键脚本（默认在线检索并尝试发布报告）
.\Run-Agent.ps1 -Target '产业 | 万华化学集团股份有限公司 | 聚氨酯 | 600309'
# 学术格式：学术 | 姓名 | 单位 | 研究方向 | 官方主页
```

> 新建批次默认取受理时的**上海日期（UTC+8）**作为截止日；历史回测可显式传 `--cutoff YYYY-MM-DD`。中断批次可用 `run --run-dir <dir> --resume` 续跑。

### 4. Chainlit 本地浏览器界面

```powershell
python -m venv .tools\chainlit-venv
& .\.tools\chainlit-venv\Scripts\python.exe -m pip install -e '.[web]'
.\Run-Chainlit.ps1
```

启动后访问 `http://127.0.0.1:8000/`（会话持久化于 `runs/.chat-history/chat.sqlite`）。支持常用对话格式：
- **单/多对象评估**：直接输入「姓名、单位」或用换行分隔多个对象（可用 `学术 | ...` / `产业 | ...` 显式指轨）
- **证据追问**：评估后直接提问，或输入 `追问 | 对象名 | 问题`
- **对象对比**：输入 `对比 | 对象甲 | 对象乙`
- **通用问答**：输入 `问答 | 问题`

### 5. 可选：安装本机 E5 向量与 mMARCO 跨编码器精排

模型文件下载到 Git 忽略的 `.tools/` 目录，按固定版本与 SHA-256 校验，研究期间不联网下载：

```powershell
uv pip install --python $py "onnxruntime==1.23.2" "tokenizers==0.22.2" "numpy>=1.26,<3"
& $py -B -m scripts.install_read_embedding   # multilingual-e5-small ONNX 量化版
& $py -B -m scripts.install_read_reranker    # 可选：mmarco-mMiniLMv2-L12-H384-v1
```

---

## 配置说明

<a id="11-llm智谱openai-compatible配置"></a>

### 环境变量（见 [`.env.example`](.env.example)）

| 分组 | 变量 | 默认值 / 说明 |
| --- | --- | --- |
| 模型连接 | `MCA_LLM_BASE_URL`、`MCA_LLM_MODEL`、`MCA_LLM_API_KEY` | 研究模型配置；详报发布须通过 HTTPS 访问智谱官方主机 `open.bigmodel.cn` |
| 推理与阅读 | `MCA_LLM_TIMEOUT`、`MCA_LLM_MAX_TOKENS`、`MCA_LLM_TEMPERATURE`、`MCA_LLM_READING_*` | 控制规划与阅读超时、输出上限与并发（默认阅读并发 `2`、温度 `0`） |
| 检索来源 | `BOCHA_API_KEY`、`MCA_OPENALEX_API_KEY`、`MCA_OPENALEX_EMAIL`、`MCA_CROSSREF_MAILTO` | 网页发现与学术索引凭据；`MCA_PAPER_MCP_COMMAND` 留空时使用自带论文 MCP |
| 排序与精排 | `MCA_READ_RANKING`、`MCA_READ_EMBEDDING`、`MCA_E5_DIR`、`MCA_PASSAGE_RANKING`、`MCA_READ_RERANKER` | 默认 `rules` / `e5` / `.tools/embeddings/multilingual-e5-small` / `hybrid`；精排需安装并设为 `on` |
| 编排开关 | `MCA_ACADEMIC_ENGINE`、`MCA_REACT_PLANNING_OUTPUT` | 学术引擎默认 `native`（可选 `langgraph`）；ReAct 输出默认 `json`（可选 `structured`） |
| 路径与隔离 | `MCA_RUNS_DIR`、`MCA_CHAT_HISTORY_DIR`、`MCA_PAPER_ARCHIVE_ROOTS`、`MCA_CONFIG_DIR`、`MCA_SKIP_DOTENV` | 自定义运行目录、会话库、历史论文归档路径或跳过 `.env` 加载 |

### 业务规则与默认预算（见 [`config/README.md`](config/README.md)）

- **预算上限（`config/thresholds.v1.json`）**：单机会外查 **150** 次、单机会研究模型 **120** 次、全批外查 **3,600** 次、每段研究 **45 分钟**；定向补查最多 **4** 轮，详报写作另计。
- **大名单抽样**：超过 **150** 个对象时，首轮合计抽取 **20** 个（含 **4** 个低公开度预留名额）；未抽中对象保留在账本中标记为未评估，不计入排除名单。
- **论文检索 MCP**：在线学术批次自动启用自带 MCP（`python -m mca_harness mcp-probe` 可验活）；`--mcp` 可接管 OpenAlex/Crossref，`--no-mcp` 关闭 MCP。
- **企业准入门槛**：最近完整财年（下限 2025）营收人民币 **5 亿元**，明确低值排除，未披露或口径不清时保持待核。

---

## 测试与开发

项目使用 Python 标准库 `unittest`，离线回归隔离 `.env` 与外部密钥：

```powershell
$env:MCA_SKIP_DOTENV = '1'
& $py -B -m unittest discover -s tests -t . -q
```

常用调试与验证命令：

```powershell
& $py -m mca_harness doctor                                  # 环境、配置与依赖自检
& $py -m mca_harness mcp-probe                               # 论文检索 MCP 握手检查
& $py -m mca_harness paper-read --paper 'arXiv:2510.04618' --offline  # 离线论文路由验证
& $py -B -m scripts.evaluate_semantic_trial                  # 七维语义预估离线演示
```

---

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [业务设计方案 V2](<docs/材料领域潜在商业客户发掘 Agent 设计方案 V2.md>) | 业务目标、双轨流程、七维评分表与准入规则 |
| [Agent 与 Harness 技术设计](<docs/材料客户发掘 Agent 与 Harness 技术设计.md>) | 分层架构、工具契约、账本事务、预算与审计规范 |
| [架构与实现说明](docs/ARCHITECTURE.md) | 设计到代码模块映射、运行时状态机与内层循环 |
| [数据契约](docs/CONTRACTS.md) | 结构化接口、事件、检索漏斗与输出字段契约 |
| [来源维护指南](docs/DATA_SOURCES.md) | 36 个 S 来源登记、连接器扩展与故障处理 |
| [证据追溯说明](docs/TRACEABILITY.md) | 引文定位、独立来源家族与核验理由码 |
| [修改记录](docs/MODIFICATION-RECORD.md) | 各轮迭代范围、离线对照数据与回归验证记录 |
| [项目开发与提交规范](AGENTS.md) | 分支规范、Python 工程约束、LFS 与 Git 提交草稿要求 |
