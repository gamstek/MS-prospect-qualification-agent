# 修改记录（审计整改，2026-11-25）

## 2026-12-08 师资与作者候选排序

- 师资目录回读先比较姓名、官网发布单位和已填研究方向，再参考来源名次。同轮候选即使跨来源或被分组重排，也在选首位之前按这套顺序比较。用户提供的官方主页优先。
- 名单先在姓名和单位相同的行中选资料较完整的代表行，再比较不同单位的同名候选。OpenAlex 在已回读的官网域名关联路径中按单位关系、姓名和来源名次选作者。在论文结果中用已给研究方向的题名命中辅助区分同名作者，沿用原件归属核验。
- 离线专项回归共 84 项，83 项通过，1 项因缺少旧版学者名单跳过。乱序输入、资料更完整的同单位记录、以及排名靠后的同名作者命中方向均有回归。Python 编译、Ruff 关键错误检查和差异检查通过。同一份 1,815 行更新版名单回放得到 1,398 个有效对象，回执闭合。验证未调用真实上游或模型。

## 2026-12-08 学者同名候选取首位

- 学术名单中原本因同名而待澄清的候选，按已给单位、核验状态、主页和资料完整度取首位，同分沿用原表顺序。受理回执保留其余行及所选行号。出生年齐全且各不相同的同名学者分别受理。
- OpenAlex 优先匹配输入单位和姓名。在已有结果中有多个可比较的作者 ID 时，按署名吻合度、匹配作品数和来源顺序选一位，沿用其匹配论文。作者索引回退只查首位。官方主页优先使用输入链接，同轮师资目录原件仅取首位。
- 移除异单位同名命中的独立诊断派单，规划和报告只使用已回读且可追溯的历史诊断。原件的署名和任职仍由现有核验规则确认。
- 本地名单回放使用同一份 1,815 行更新版学者名单。原有 42 组同名候选共 85 行待澄清，改后每组一行进入有效名单，共新增 42 个可评估对象，43 行保留在受理回执。有效对象由 1,356 增至 1,398，回执闭合，既定抽样为 20 人。该回放未调用上游或模型。
- 离线专项回归 138 项，137 项通过，1 项因本地缺少旧版名单而跳过。覆盖按输入顺序处理同分、按作者 ID 过滤论文、只回读一份官方主页、以及兼容历史诊断。受理全组回归 33 项，27 项通过、3 项跳过，3 项既有企业名单数量断言仍受本地名单版本影响。Python 编译、Ruff 关键错误检查和差异检查通过。

## 2026-12-08 学术原件优先与年报前置核验

- 学术全 Q 卡策略开启检索深度路由时，可选扩搜为 Q02 的 OpenAlex 机构查找和论文查询保留完整机会。作者与单位已匹配、日期合规且具有实验线索的 DOI 可在已有原件复用后，按预计 2 至 3 个请求优先回读一条出版方路径。无合格候选时释放余量。每次请求仍经过首查保护、单机会和批次的扣账检查。
- 企业正式年报先走已有规则和原件核验。模型收到各已核字段及定位，补读聚焦未核字段、其他口径以及不同维度的证据。正式入账沿用同一核验器。中断后续跑可在模型没有候选时补齐规则核验结果。
- 只读历史账本核对。孙宝德的上限 4 和 6 两组各有 17 条论文发现，10 条已匹配作者与单位，4 条通过现有出版方候选检查，预计各需 3 个请求。两组均未回读这些原件。上限 4 的宝钢和华友钴业留存年报分别通过主体和方向核验各一项，财务表原件仍有需要补齐的列头、行或封面版式。 [并发对照](../runs/外查并发阈值复验-20261208-170243/capacity-summary.json)
- 本地模拟专项回归 57 项通过。顺序和并行首查用例均验证两步论文检索及三请求原件回读，覆盖作者单位未匹配和预算不足。年报用例验证规则先于阅读、待核字段触发不同维度的补读以及续跑入账。全量回归 1,295 项，其中 1,288 项通过、3 项跳过，既有名单数量断言 4 项失败。最后调整首查预算后重跑专项回归。改动后真实调用的覆盖率与耗时待配对验证。

## 2026-12-08 已读年报的低档证据复核

- 历史账本与源码核对。万华化学年报的财务首读在自动化原句前结束。Q04 复核看见原句时，该卡只接纳实际使用记录对应的自动化档位。按维度登记已复核状态使 Q11 随后跳过同一份年报。
- 同一原件按已复核的判断项去重。复核较低档时优先送入先前核过且符合线索的原文段。产业根机会从封面主体匹配的正式年报提取本公司已启用实验室或高通量自动化平台的弱档候选，继续经过原文、归属和档位核验。
- 历史路径离线复盘复现了 Q11 原先只选标准页，修复后将年报第 14 页送入复核。同一原件使用实际配置模型重跑三次，均核入自动化 1 档，加权覆盖率由 45% 到 55%。共发出 3 次模型请求，外部检索为 0。 [路径复盘](../runs/外查并发阈值复验-20261208-170243/implement-stage/routing-after.json) · [真实模型回放](../runs/外查并发阈值复验-20261208-170243/implement-stage/frozen-model/summary.json)
- 本地模拟覆盖同文较低档复核与原件去重。年报提取负例覆盖尚未上线、供应商或客户动作、第三方年报、摘要或转载，以及集团记录误用于场所机会。
- 真实调用对照采用两份名单，各跑外查上限 2、4、6。名单内固定模型、规则、截止日、预算、单上游上限 1 和模型上限 2。两机会名单逐卡首查，三机会名单并行首查。六组均达到请求预算后收尾，共发出 594 次外查，284 次博查均返回 HTTP 200。三机会的上限 2 组在第 93 次外查后中断，续跑发出余下 15 次。中断时两次模型请求缺少返回记录，账本保留该状态，耗时按两段运行记录。首部主体检查补严前的一组单列为预跑。 [正式对照](../runs/外查并发阈值复验-20261208-170243/capacity-summary.json) · [账本及原件核对](../runs/外查并发阈值复验-20261208-170243/verification.json)
- 两机会名单的万华自动化 1 档三组均入账，加权覆盖率按上限 2、4、6 分别为 80%、50%、65%。三机会名单中，宝钢分别为 25%、10%、0%，华友钴业分别为 15%、15%、50%。两位学者各自的三档覆盖率均为 0%。固定请求轨迹回放中，两机会三条轨迹的排队平台均位于 3，三机会连续运行的两条轨迹均位于 6。三机会将上限从 2 提到 4 已取得 2 至 6 累计排队收益的约 95%。在这两类负载内，实用档位分别取 2 和 4。 [固定轨迹回放](../runs/外查并发阈值复验-20261208-170243/gate-replay.json)
- 最终相关离线回归 50 项通过，变更的五个 Python 文件编译通过，两处取证模块的 Ruff 检查与 `git diff --check` 通过。补严年报归属前的全量回归共 1,291 项，1,284 项通过，3 项跳过，4 项名单数量断言因本地名单版本差异失败。 [最终专项回归](../runs/外查并发阈值复验-20261208-170243/implement-stage/targeted-regression-final.log)

## 2026-12-08 限额并发编排试点

- CLI 和应用运行入口支持 `baseline`、`rolling`、`batch` 和 `parallel-first`。首次运行冻结模式与在途上限。滚动执行按已知依赖补工作槽，已确认原件链接或 DOI 的待办可以提前回读。共享回读名额的候选仍按原有整组排序。批内跨对象使用独立机会状态与模型计费，父子机会按归属顺序派发，整批在完成后统一排序。
- 宿主在机会和批次两级预算内原子预留首查额度。外部请求、同一上游和模型请求分别限制在途量。HTTP 429 只使对应上游进入退避。账本记录请求入队、发出、返回、结果暂存和观察入账。确认未发的请求可重试，已发但缺结果凭据的请求记为待核。批次时限同时用于任务派发和传输超时。
- 源码核对与受控模拟。覆盖快检索解锁回读、错误链接保持待核、并发补查无法挤占首查、模型调用归入各自机会、429 下其他来源继续、到期前未发请求返还额度，以及无结果凭据时停住续跑。模型并发测试使用本机回环 HTTP；博查与智谱实际调用均为 0。
- 冻结回放。四种模式加一组 LangGraph 并行首查使用同一学术和产业名单、规则、截止日及夹具。每组留下 5 份原件、9 条已核事实，逐卡回执、目录原件指纹、七维评分、采购窗口和用量一致。两机会各记 58 和 63 次夹具请求，真实上游请求为 0。账本快速检查全部通过。 [逐组账本与源码指纹](../runs/并发编排-冻结对照-20261208/replay-results.json)
- 并发复验。回放初期复现共享连接读写竞争与 Windows 上重复覆盖同一份原件的问题。序列化连接访问、复用相同指纹的正文，并将已返回结果的持久化重试与上游重发分开后，原生引擎的并行首查连续 15 次与基线的逐卡回执、请求用量和评分一致。线上尾延迟、配额和大名单吞吐量待同输入实跑确认，继续默认 `baseline`。
- 全量离线回归 1,289 项，1,282 项通过，3 项跳过。4 项失败沿用此前记录的名单数量差异，本地企业名单有 253 行，更新版学者名单有 1,815 行。最终编排、LangGraph、首查、网页检索和 CLI 专项回归 103 项通过。CLI 离线试跑确认 `--scheduling rolling` 生效并留下 9 条已核事实。变更的 Python 文件编译和针对性 Ruff 检查、`git diff --check`、归档源码指纹核对均通过。

## 2026-12-08 试点合入主目录与统一浏览器入口

- 将学术 LangGraph 编排、结构化规划、工序复核与定向补查整合到主目录。沿用主目录的检索深度路由、Q 卡实查统计和已返回工具结果的持久化；两个编排引擎共用账本、预算、核验和七维分档。
- 合并断点恢复时，收到并落盘的结果会在续跑时结算一次。没有结果凭据的上游调用会停在待确认状态。原生编排仍是新批次默认，历史批次沿用已记录的引擎。
- 演示报告与保留期回归从仓库自带夹具重建临时账本。单卡重试测试明确使用单卡调度口径，默认全 Q 卡路径另有回归。
- 离线回放和模拟共运行 1,271 项回归，1,264 项通过，7 项因隔离目录缺少本地名单而跳过。同输入双引擎对照的原件、入账证据、七维分数、Q 卡雷达和缺口一致。模拟中断续跑复用了已持久化的结果。真实检索和智谱调用留待在线验证。
- 浏览器版统一从项目根目录的 `Run-Chainlit.ps1` 启动，复用根目录的本地会话与配置。临时测试产物、服务日志和框架生成的欢迎页留在本地。
- 主目录离线复核运行 92 项，85 项通过，3 项因原版学者名单缺失跳过。4 项名单数量断言在合并前源码使用同一份本地文件时同样失败，固定期望数量与更新后的名单不同。
- 本机启动验证确认主页、自定义脚本和样式均返回 HTTP 200。确认试点没有评估在跑后关闭了旧端口。

## 2026-12-08 独立检索深度路由

- 在编排层接入独立的缺口路由。已有同 DOI 原件或能回答未核字段的未读段落时，优先复用。已有明确原件定位时安排单步核验。已读原件有可追溯的关联线索时，沿现有来源路径查另一份原件。只有新回读正文能对应开放缺口、生成之前未执行且预算允许的下一跳时，才可据此继续追证。路径与请求成本记录在任务和账本中。
- 可选补证共用首查后的剩余请求，每轮最多两项。同一缺口的本地复用先于外部查找，其他缺口可以安排在同一轮。能匹配开放缺口的候选按缺口分组，其余候选按 Q 卡分组。采购结果与履约验收各自核验。整组已选任务及首次卡片计数原子入账，续跑按已存顺序继续。现用配置开启 `budgets.adaptive_retrieval_depth`，关闭开关或使用缺少该项的旧快照可走历史策略。
- 此实现把 Adaptive-RAG 的分流思想应用到已核资料和 Q 卡缺口，使用可追溯的账本条件。可行的取证动作继续由既有规则或模型选择。证据追溯、七维评分、采购窗口和分档继续使用现行核验规则。 [Adaptive-RAG 原文](https://aclanthology.org/2024.naacl-long.389.pdf)
- 冻结对照采用五位学者原有的 150 请求和 120 模型调用上限，只重算新旧宿主的候选选择。谢毅保留 Q04 平台追证，将另一笔 Q05 基金补查换成 Q02 论文原件。陶新永同一经费缺口只安排一条。薛其坤、陆延青的选中动作一致，赵智胜无合规候选。另用苏良碧历史原件核验零请求同 DOI 复用，以谢毅原件模拟验证下一跳判定。外部请求和模型调用为 0，新增入账事实为 0。 [冻结回放](../runs/检索深度路由-冻结回放-20261208/replay-results.json)
- 相关离线测试 441 项通过、12 项跳过，覆盖本地补读、原件追证、历史成本超出剩余额度时停止、采购生命周期、中断续跑及任务写入回滚。独立扩测中的作者重试顺序和归档夹具缺失两项仍分别失败，在修改前版本已复现。`git diff --check` 通过。

## 2026-12-07 按开放缺口和已读线索编排补查

- 五份冻结账本的 33 次定向搜索中，29 次追经费，4 次追采购后续。适用卡仍逐轮首查。规划器在有开放缺口、该卡已有实际搜索且能预留后续卡预算时，每轮可以提出一条定向补查。宿主检查本对象已核引文或同卡候选、单一公开检索来源、实际发出的历史查询以及卡片尝试次数，记录线索和轮次供续跑核对。公开检索来源按宿主核准的查询发出。需要项目号、论文号或专用过滤条件的入口仍使用既有流程。
- 补查候选通过现有预算筛选后，模型先能看到各缺维的可行代表，随后再看到同类备选。共享平台补查可从已归属的论文原件提取跨 PDF 行的实际方法原句。归档题名和正文排版不同仍可保留这类线索，继续核对设备、执行方和任务归属。来源检查重验证原句，证据校验、七维评分、采购窗口与分档均沿用现行规则。
- ARIS 核对了三篇官方摘要。借鉴已读事实驱动的多步检索、按问题状态分配检索深度，以及利用历史查询与覆盖判断停滞。沿用项目已有规划器和预算，无需训练新的分类器。论文报告的结果来自各自的问答或深度检索基准。 [IRCoT](https://aclanthology.org/2023.acl-long.557/) · [Adaptive-RAG](https://aclanthology.org/2024.naacl-long.389/) · [RAAC 预印本](https://arxiv.org/abs/2608.15191)
- 冻结对照使用五个批次各自的配置快照。谢毅新增一条 Q04/S40 实测仪器补查，来源核对通过，篡改型号的引文被拒绝。赵智胜以历史 Q24 候选及下一轮预算为底，离线注入模型动作，验证定向查询可通过准入。五个原账本指纹一致。回放新增原件及已核事实均为 0，每人归档覆盖率仍为 20%，采购窗口均为未知。没有在线调用模型或检索。 [冻结回放结果](../runs/检索编排-冻结对照-20261207/replay-results.json) · [ARIS 摘要核验回执](../runs/检索编排-冻结对照-20261207/aris-coverage.json)
- 离线回归共 415 项，403 项通过，12 项按夹具条件跳过。模拟搜索服务确认实际送出的查询保留原文锚点，并记录单来源的请求。额外运行的两项测试分别报作者重试顺序断言和 `R-DEMO-FIX` 归档夹具缺失，均在修改前提交的隔离副本上复现。`git diff --check` 通过。

## 2026-12-07 中断恢复、Q 卡实查和证据核验

- Chainlit 在首个对象启动前保存本次名单、每个对象的批次编号与运行模式。重开原会话后输入「继续评估」，可续跑未完成的批次、启动尚未执行的对象或单独补发报告。已结束的对象使用既有结果，主动停止会取消相应队列中的未完成项目。
- 执行器按任务保存请求计费及已返回结果，再用现有账本事务提交观察、原件、事实和检查点。续跑优先复用已保存结果，对只有占用键的任务重新开放执行。带零请求的去重观察保留审计，实查数按有已记录请求的不同 Q 卡复算。已经计费的请求继续计入原预算。
- 论文索引中的基金字段保留项目追查价值。方向判断校验引文是否支持申报的证据档位，理论段和基金索引无法替代实物方法。七维权重、计分公式、分档门槛与证据引用结构沿用现有方案。
- HTTP 传输层对中文链接做编码并保留原始追溯网址。模型解释保留完整分句，无法保留时使用同一已选动作的说明。原有决策、动作和引文仍可查回。
- 冻结验证中，陶新永旧报告的 21 张复算得到 16 张已实查，5 张零请求去重卡待核。临时副本恢复 6 条任务，其中 Q02 已有其他实查记录。6 条模拟空响应使副本记录达到 21 张，未增加真实证据。薛其坤方向 2→1、区间 8–88→4–84。谢毅剔除纯理论误入账后仍为方向 3 档、区间 12–92。两人覆盖率均为 20%，分档仍待验证。中文附件以原链接验证了请求行编码，在线可下载性未验证。陶新永的原断句以既有模型事件验证。原账本指纹一致，外部调用为 0。 [冻结回放结果](../runs/中断续跑与证据核验-冻结回放-20261207/replay-results.json)
- 472 项相关离线回归通过。扩测中的 3 项重试卡额和排序断言在修改前的提交上独立复现。

## 2026-12-07 编排与规划故障修复

- 离线故障注入。取消时停止新工具派发，将已经返回的观察、原件和任务完成状态原子入账。未完成的核验留给续跑，保留尚未完成的轮次。验证了原生和 LangGraph 两条路径均不会重发已入账的任务。
- 离线故障注入。LangGraph 把规划前的模型调用计数写入主账本。图检查点丢失后复用已入账计划，已计费且发卡记录不完整时暂停。测试覆盖旧批次审计恢复、主动取消重启及无进展轮次计数。
- 离线模拟。新试点批次锁定实际使用的规划器和格式。原先启发式批次裸续跑会切换到 ReAct，故障样例模拟产生 11 次模型请求，修复后为 0。模型配置缺失时在批次写入前返回错误。使用本机假子进程验证，运行结束后回收程序启动的论文 MCP 进程，调用者提供的进程由调用者管理。
- 离线模拟。拒绝畸形来源、过滤条件、缺失动作和非有限数值。停止状态由宿主认定，模型无法伪造取消、借用其他对象的任务作依赖或写入宿主发现链标记。移除每轮固定 20 批的派发上限，验证已就绪的 22 张 Q 卡都能按顺序派发，预算检查仍由原逻辑执行。
- 历史回放。A. Cooper 公开归档材料以相同输入、规则和预算在原生与 LangGraph 各跑一批。两套均保存 22 条观察、4 份原件、4 条已核事实，核验 Q02。逐卡回执、七维数据、评分、缺口、停止原因与 58 次离线预算记账一致。两份证据账本和报告均通过校验，详细正文使用离线替身，实际检索和模型请求均为零。
- 离线回归。Windows Python 3.12 的 CLI、Chainlit 和 LangGraph 共存环境执行 1,227 项测试，1,220 项通过，7 项因工作树缺少真实名单工作簿而跳过。专项格式检查、编译检查、`git diff --check` 和 `runs/` 忽略规则核对通过。

## 2026-12-07 ReAct 结构化规划试点

- 源码核对。ReAct 规划新增 `json` 和 `structured` 选择，默认沿用 JSON。试点使用模型的单一 `propose_actions` 函数传回待审批动作，在本地校验格式后继续执行现有 Q 卡语义检查与宿主准入。读取、核验和报告流程继续使用原实现。批次记录首次选择和实际模型调用；格式失败受修复次数和统一模型预算约束。
- 真实调用。两次不含项目上下文的合成请求验证了当前 `glm-5.3-flash` 对单一函数提案的非流式及 SSE 支持。两次均返回一条可解析的动作提案，未执行函数。试点先使用非流式规划，保留原件阅读的流式配置。
- 离线模拟。覆盖格式缺失、错误函数名、多个函数调用、无效 Q 卡、有界修复、HTTP 失败、取消与模型预算计数。通过真实 LangGraph 调度和共用应用入口检查首次启用和续跑选项。
- 真实规划与历史回放。对 A. Cooper 使用同一批公开原件、模型、规则和一轮相同预算，原件读取和外部检索使用冻结回放。JSON 和结构化组各完成 1 次模型规划，各产生 2 项有效动作、4 份原件、4 条已核事实，核验 Q02，方向为 1/15，其余维度为 0。同轮 JSON 为 4,375 token、3.903 秒，结构化为 5,016 token、8.908 秒。另有 1 次准备调用在模型返回后因脚本汇总报错，保留独立回执，未纳入配对。实际模型调用共 5 次，包含 2 次合成探测，实际检索请求为 0。真实对照后收紧了嵌套字段类型，最终代码另做离线回放。单案例单轮结果不用于估计总体覆盖率或延迟。
- 离线回归。收紧嵌套参数前的全量回归 1,203 项通过，7 项因缺少真实名单工作簿跳过。最终代码的 8 项结构化专项测试和 CLI 离线冒烟通过。最后一轮全量复跑中断，未取得结束结果。本地格式检查和 Git 空白检查通过。

## 2026-12-07 LangGraph 学术编排试点

- 源码核对。以已验证的 Q 卡与报告分支 `6259edd` 为基线。CLI 和 Chainlit 可为新学术批次选择 LangGraph，批次冻结引擎选择，后续按原引擎续跑。两个引擎共用选卡、预算、取证、核验、评分和报告。产业机会、独立采购标包和预算项目沿用原流程。
- 源码核对。LangGraph 使用批次内的 `langgraph.sqlite` 保存阶段和轮次。工具观察、已核事实和任务状态在同一笔账本事务入账。图检查点未写入时，续跑从账本恢复已完成任务和关联原件。已入账的发卡计划也用于恢复。模型已经消耗调用额度、发卡记录却未完整写入时，以及只有出站记录而缺少完成记录的请求，均留待核对并暂停该对象的自动重发。学术对象主动取消后保持可续跑状态。
- 历史回放。固定 A. Cooper 和万华化学的输入、公开原件、规则和时钟，以独立目录保存两套 `R-LANGGRAPH-REPLAY` 账本和报告工件。两套均得到 45 项任务、45 条观察、5 个原件版本、9 条已核事实。逐卡结果、七维雷达图数值、评分、停止原因与离线预算一致。实际网络与模型请求均为零。详细正文使用离线测试替身。
- 离线模拟。故障注入验证了发出请求前、请求返回后但尚未入账、入账后但图检查点未写入、模型完成记录缺失和主动取消等恢复路径。还验证了最后一轮原件回读续跑、SQLite 回滚和重复启动时保护原快照。
- 离线模拟。Windows Python 3.12 下通过 CLI 的导入、运行、续跑冒烟以及 Chainlit 研究入口与报告发布冒烟。复现了新装 Chainlit 2.12.0 时的 OpenTelemetry 导入错误，通过约束 web 扩展的 OpenTelemetry SDK 版本恢复启动。Python 3.10 已验证依赖解析。在线检索、智谱详细报告与线上异常分布仍待验证。
- 离线回归。完整依赖环境执行 1,202 项测试，1,195 项通过，7 项因工作树缺少真实名单工作簿而跳过。LangGraph 专项 10 项全部通过。源码格式检查和 Git 空白检查通过。

## 2026-12-07 单机会请求预算与个人页资助线索

- 新批次单机会外部请求上限从 100 调至 150，研究模型调用上限为 120，批次请求上限为 3,600。名单抽样阈值为独立的 150 个对象，抽样回执按实际配置显示。历史批次和续跑沿用各自的配置快照。
- 同一机会的 Q 卡首次核验按核验顺序发放，修复并行连接器扩展查询时抢掉另一张卡首次请求额度的问题。普通回读和补查仍使用现有并发。
- Q05 可从同一学者的官方个人主页提取明确的杰青、优青获资助类别、年份和原文位置。按姓名、单位、类别和年份定向发现公开立项或资助名单。同一补查名额内，已具名的资助类别优先于受资助人不明的论文索引编号。评分锚点和采购窗口继续按现行核验标准确定。
- 历史回放确认旧 0% 和后续实跑 20% 的官方主页正文相同。旧 HTTP 快照的归属候选未通过核验。用后续 HTTPS 快照，现行规划与注册器通过 2021 年和 2015 年两条 Q05 定向检索，并对年份篡改和跨类别回读拒绝。回放消耗 0 次外部请求，未取得新立项原件或更新业务评分。 [冻结回放结果](../runs/孙东明-覆盖诊断回放-20261207/funding-replay.json)
- 离线验证 248 项相关回归通过。150 次预算下，额外重复 12 次多请求连接器压力测试，全部适用卡均获得首次请求。新批次配置和名单抽样通过项目建账入口离线核对，未重新在线评估孙东明。

## 2026-12-07 单对象全 Q 卡核验

- 单对象主机会按当前学术或产业手册发放卡片。首次核验卡额取分轨清单，并按轮留出可以随来源结果重新判断的前置条件。独立卡可以经过零命中、来源受限及模型预算用尽等状态继续执行。
- 按原机会保留请求、模型、墙钟、合规、采购前置条件及评分规则。逐卡回执以任务和关联回读为依据，区分支持证据、已查未获支持、来源受限、前置条件待核。简版与详细版报告读取同一回执。
- 离线回归覆盖学者、企业、低模型预算和硬请求预算。孙东明真实回归用完 100 次请求并通过报告校验，实际查过 18 张卡，方向 3 档，七维覆盖率由历史 0% 到 20%。实测发现 Q21–Q23 已排队但被预算预检拦下。修正后用会连续追加请求的离线来源回放，同预算下 21 张适用卡均取得首次请求。 [实跑回归对照](../runs/孙东明-Q卡全覆盖实测-20261207/实跑回归对照.md)

## 2026-12-07 论文阅读与合作实物任务核验

- 对照同一冻结论文原件处理 Q02、Q03。按同一材料选择制备、表征和目标署名段。综合复核从账本恢复已读段落编号，再按现有字符预算组装输入。
- `DIR-MATERIAL-TASK` 可以记录署名归属明确的合作实物任务。具体执行方仍由 Q03 核实。合作证据参与方向分数，执行关联、试点和优先分档仍按原有执行证据要求判断。
- 语义核验给出支持结论却遗漏有效的引文编号时，只使用已经核对的原引文补问一次。规则兜底识别原件明确完成的制备和表征，并区分伦理审批和实际执行。
- 孔德领同一 DOI 的规则对照使用真实智谱候选和原引文。前版方向维持 2 档，新版升至 3 档，分数区间由 `12–72` 提高到 `16–76`，七维覆盖率均为 `40%`，采购窗口均待核。两组均未调用模型或检索。线上阅读对照和离线核验保存在 `runs/孔德领-论文原件同预算对照-20261207/`，线上阅读只调用智谱。
- 601 项相关回归通过。依赖本地缺失归档 `R-DEMO-FIX` 的一项发布测试未纳入。

---

> 文档目的：保留本轮审计结论与本轮修改的可追溯记录，说明每个问题的根因、修复方式、代码/测试证据与验证结果。
> 配套文档：[`ARCHITECTURE-STATUS.md`](ARCHITECTURE-STATUS.md)（当前架构设计状况与待解决问题）。
> 代码基线：`E:\材料科学项目`；解释器：`C:\Users\admin\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`（Python 3.12）。
> 本轮修改未使用 git（仓库未初始化），以文件、行号、测试与冻结批次产物作为证据。

---

## 0. 结论摘要

| 项目 | 审计基线（本轮修改前） | 当前（本轮修改后） |
|---|---:|---:|
| 测试用例 | 431 | **582**（全绿，20 个测试模块） |
| 测试代码 | 7,225 行 / 13 个文件 | 10,924 行 / 21 个文件（含 `__init__.py`） |
| 运行时代码 | 18,004 行 / 40 个文件 | 24,483 行 / 52 个文件 |
| 总代码（运行+测试+脚本） | 27,255 行 / 56 文件 | 37,433 行 / 76 文件 |
| 行覆盖率 | 83%（9,886 stmt / 1,642 miss） | **85%**（13,541 stmt / 2,093 miss） |
| 演示批次 | MAIN/FIX 两批 | **MAIN/FIX/LIVE** 三批 |
| 真实只读链路 | `--live` 有检索但 0 文档 / 0 事实 | **6 份原件 / 2 条候选 / 1 条已核事实**（R-DEMO-LIVE） |
| 优先名单可达性 | 默认流程不可达 | 窗口/硬门槛路径可达，有端到端用例 |
| 证据事务 | 观察与 claim 分事务 | 观察+原件+正文+claim+检查点同一事务 |

**结论**：本轮修复处理了审计中的全部 7 项高严重度问题（其中 S2 为部分闭合）；18 项中严重度问题中多数已修复，少数降级为“部分闭合/进入后续阶段”；2 项低严重度问题中 1 项修复、1 项保留。当前实现适合进入**受控影子试点/真实批次评估**，尚不适合直接作为自动触达或生产 CRM 写入系统。

---

## 1. 审计记录存档

### 1.1 审计基准与方式

- 设计依据：`材料领域潜在商业客户发掘 Agent 设计方案 V2.md`、`材料客户发掘 Agent 与 Harness 技术设计.md`；`Paper_Search_MCP_ARS_Architecture_Review.md` 作为可借鉴机制参考，不视为强制条款。
- 审计方法：需求—实现双向追溯、静态代码审查、动态复现实验、全量测试与覆盖率测量、配置内容保真核对、真实 MCP 探针。
- 原始审计结论：整体 **B− / 部分实现**；核心研究闭环约 85–88%，外部来源接入、窗口生命周期、业务交付物、合规执行等分域明显落后；问题不是“代码规模小”，而是**若干子系统已实现但未接入运行时**。
- 原始审计限制：只读代码与运行行为，不判断代码风格/命名；无法从仓库判断的业务口径、来源授权、真实效果指标列入“待确认”。

### 1.2 原始高严重度问题及本轮状态

| 原始编号 | 原始问题摘要 | 原始等级 | 本轮状态 | 对应修改/验证 |
|---|---|---|---|---|
| S1 | 真实来源“检索→读原件→证据”链断裂，`--live` 0 文档/0 事实 | 高 | **已修复** | §2.1；`test_fixes.LiveReadChainTests`、`FakeMcpE2ETests` |
| S2 | 机会生命周期缺失：不能拆执行单元/确认实验环节/新建独立机会 | 高 | **部分修复**（子机会已实现；按基地/项目号拆分仍依赖输入字段，见 STATUS） | §2.2；`WindowLifecycleTests` |
| S3 | 窗口状态与优先名单不可达 | 高 | **已修复** | §2.2；`PriorityReachabilityTests` |
| S4 | 阶段机/研究手册基本未执行 | 高 | **大部分修复**（六阶段持久化+审计；手册声明字段仍未全量执行） | §2.3；`RuntimeResilienceTests` |
| S5 | 观察/证据非同一事务；崩溃续跑丢已提交观察 | 高 | **已修复** | §2.4；`AtomicEvidenceTests` |
| S6 | 停止条件不完整（同源重复/截止/禁联/窗口终结） | 高 | **已修复** | §2.5；`RuntimeResilienceTests.test_batch_deadline_stops_with_cutoff_reason` |
| S7 | 设备 4/5 门槛松动，可虚高集成分 | 高 | **已修复** | §2.6；`StrictDeviceAndConflictTests` |

### 1.3 原始中/低严重度问题及本轮状态

| 原始编号 | 原始问题摘要 | 原始等级 | 本轮状态 |
|---|---|---|---|
| S8 | 异常路径用空壳机会覆盖记录；批次状态不一致 | 中 | 已修复 |
| S9 | 冲突判定过粗且无裁决流程 | 中 | 已修复（同单元+时间分组；`resolve-conflict`） |
| S10 | 合规（PII/留存/数据分级/权限/robots）多为声明 | 中 | 部分修复（PII 入库脱敏、留存 prune、report/claim 权限；分级/robots/outreach 未执行） |
| S11 | 需求匹配与业务交付物半成品 | 中 | 大部分修复（角色/需求卡/设备映射/试点卡/代表机会；五时间戳与接口四层自动抽取未做） |
| S12 | MCP 通道存在但未接入研究路径 | 中 | 部分修复（`--mcp` 路由 + fake E2E；真实 MCP 搜索批次未跑） |
| S13 | 按文件抽样、混合单文件失败 | 中 | 已修复（批次级 100/20/4 + 混合自动分轨） |
| S14 | 预算/并发/重试部分未执行 | 中 | 部分修复（墙钟/模型/请求/读原件预算、线程并发；跨批缓存与精细退避未做） |
| S15 | 配置字段大量未被运行时消费 | 中 | 部分修复（阶段卡池、窗口映射、学术硬门槛、expected_facts 入任务；手册 handoff/card misjudgments 等仍声明） |
| S16 | 报告与审计字段不完整 | 中 | 大部分修复（URL/版次/角色/行动字段；审计仍只记参数摘要键而非完整参数） |
| S17 | LLM 规划器未测试、失败静默 | 中 | 部分修复（回退测试 + `llm_fallback` 审计；真实模型未接） |
| S18 | 设备映射 helper 未接入交付物 | 中 | 已修复 |
| S19 | 独立性回退规则可能过度合并 | 低 | 未修复（保留，见 STATUS） |
| S20 | 混合名单错误信息/文档表述 | 低 | 已修复（混合单文件自动拆轨，错误信息不再触发） |

> 原始审计的完整分域评分、77 项检查点计数等保留在当时的审计报告（会话记录）；本文件保留其结论与问题编号，后续以本文件 + [`ARCHITECTURE-STATUS.md`](ARCHITECTURE-STATUS.md) 为准。

---

## 2. 高严重度问题修复明细

### 2.1 S1：打通实时“检索 → 读原件 → 证据”

**根因**
- 规划器只发搜索动作；搜索连接器返回命中条目但不下载原件；
- `runner._read_observations` 遇到没有 documents 的观察直接跳过；
- 读路由固定选择通用 `read_document`，不会按来源调用 OpenAlex/Crossref 适配器；
- 没有实体相关性校验，任意标题都可能被规则读者写成事实。

**修改**
- 宿主新增确定性读原件步骤：搜索命中若没有文档版本，按来源生成 `read_document` 任务（每观察最多 2 条、每轮最多 4 条），计入请求预算。实现：[`../mca_harness/runtime/runner.py`](../mca_harness/runtime/runner.py) `_auto_read_tasks`（约 555 行）。
- 注册表按来源声明选择读取适配器；OpenAlex/Crossref 的 `read()` 返回带标题/DOI/出版日/出版者/摘要的类型化 `DocumentVersion`。实现：[`../mca_harness/tools/registry.py`](../mca_harness/tools/registry.py) `_read_connector`（990 行）、[`../mca_harness/tools/connectors/openalex.py`](../mca_harness/tools/connectors/openalex.py)、[`../mca_harness/tools/connectors/crossref.py`](../mca_harness/tools/connectors/crossref.py)。
- 规则读者先做实体/机构相关性校验（名称、单位、集团、执行单元出现在正文/标题/作者机构中），不相关命中不得产生事实。实现：[`../mca_harness/runtime/planner.py`](../mca_harness/runtime/planner.py) `_entity_related`（393 行）与 `_rule_claims` 校验（348 行）。
- 学术检索增加作者/机构过滤，提升上游召回精度：[`planner.py`](../mca_harness/runtime/planner.py) 226 行、[`openalex.py`](../mca_harness/tools/connectors/openalex.py) `_search_url`。
- `DocumentVersion` 增加 `identifiers/raw` 溯源字段，读原件后可保留 DOI、作者、机构等元数据：[`../mca_harness/domain.py`](../mca_harness/domain.py)、[`../mca_harness/tools/base.py`](../mca_harness/tools/base.py)。

**验证**
- 离线定向测试：`tests/test_fixes.py::LiveReadChainTests` 证明“读原件→类型化文档→规则事实→核验 accepted”。
- MCP 路由 E2E：`FakeMcpE2ETests` 用 fake MCP client 走通 `search_papers` 并返回逐源条目。
- 真实只读 smoke：[`../runs/archive/R-DEMO-LIVE/reports/manifest.json`](../runs/archive/R-DEMO-LIVE/reports/manifest.json)：
  - 10 任务 / 6 份可复核原件（OpenAlex+Crossref）；
  - 2 条候选事实、1 条已核事实（DIR-MENTION，锚点 1；另一条因引文/层级被拒）；
  - `traceability_issues=[]`；停止原因 `S_BUDGET`（读原件请求计入预算）。
- 说明：该 smoke 用公开可检索英文实体证明链路，不代表中文名单在上游索引的召回质量；重跑依赖网络。

### 2.2 S2/S3：机会生命周期、窗口与优先名单

**根因**
- 窗口事件只在有 `project_ref` 且公告项目号匹配时写入；默认 intake 不产生项目号；
- `in_research` 无映射来源，优先档要求窗口在研/意向/征集，导致默认流程永远“待验证”；
- `window_deadline` 字段从未赋值；同日相反事件用排序最后一条代替，容易误判；
- 关闭窗口后不能在运行期新建独立机会；学术优先档只检查身份，未落实“材料实验/平台任务”硬门槛。

**修改**
- `Opportunity` 新增 `stage` 与角色/场址字段，并支持 `parent_opportunity_id` 子机会：[`../mca_harness/domain.py`](../mca_harness/domain.py)。
- `window_willingness_map`：研究/建设任务事实 → `in_research`；正式有效征集 → `open_solicitation`；只作用本机会，不关闭其他机会。实现：[`../mca_harness/runtime/runner.py`](../mca_harness/runtime/runner.py) `_update_window`（714 行）。
- 从公告事实/引文提取截止日期并写 `window_deadline`（`util.extract_deadline`）；同日多个相反状态保持待核并写 `window_ambiguous` 审计事件。
- 关闭窗口后若出现独立项目号的新任务证据，自动建子机会（带父 ID、项目号、queued 状态），父机会保持排除：[`runner.py`](../mca_harness/runtime/runner.py) `_maybe_followup`（809 行）。
- 学术优先名单增加硬门槛：进入优先档前必须有已核“材料实验/平台任务”类事实；由 `thresholds.qualification.academic_hard_gate_fact_classes` 配置，[`../mca_harness/decision/tiers.py`](../mca_harness/decision/tiers.py) `_hard_gate_evidence`（102 行）。
- 新增配置：`thresholds.window_willingness_map`（v1.0.3）、学术硬门槛（v1.0.5）、读原件预算（v1.0.4）。

**验证**
- `tests/test_fixes.py::WindowLifecycleTests`：研究任务 → in_research 且截止日写入；同日相反事件保持 unknown；关闭窗口生成子机会。
- `PriorityReachabilityTests`：in_research + 学术硬门槛 + 资格 + 完整高分 → `PRIORITY`。
- 现有验收 `ClosedLotTests` 仍然通过（中标只关本机会、另一机会可继续研究）。

**未闭合**
- 按基地/执行单元/多项目号自动拆分仍依赖输入列/公告解析；默认 `site` 为空，`experiment_stage` 仍可能“待定位”（见 STATUS）。
- `window_deadline` 已入账但尚未驱动运行停止或优先级排序（见 STATUS）。

### 2.3 S4：阶段机与研究手册

**根因**：runner 每轮固定传 `stage="planning"`，阶段只作为日志文本；playbook 的 `allowed_cards/handoff_fields` 等未被规划器/报告消费。

**修改**
- 六阶段显式状态并持久化：`attribution → planning → executing → verifying → gap_check → freezing`；每次迁移写 `stage_transition` 审计事件。实现：[`runner.py`](../mca_harness/runtime/runner.py) `_set_stage`（289 行）。
- 规划器按当前阶段过滤 playbook `allowed_cards`：[`planner.py`](../mca_harness/runtime/planner.py) 151–153 行。
- 阶段卡池、执行、核验、缺口复核、冻结均在 `_round`/`_freeze` 中有对应行为；报告 §2.1 展示机会当前阶段。

**验证**：`tests/test_fixes.py::RuntimeResilienceTests.test_stage_machine_reaches_freezing` 断言迁移顺序与最终 `freezing`；全量既有验收不受影响。

**未闭合**：playbook 的 `handoff_fields`、`entry/exit_conditions` 文本、卡片 `misjudgments/requires_fields` 仍为声明式，未逐字段执行。

### 2.4 S5：证据事务、崩溃续跑与错误路径

**根因**
- 观察+文档+检查点在同一事务，但 claim 在之后单独事务写入；
- 续跑只处理本轮已执行任务，已提交但未读取的观察不会补读；
- 批次异常路径用“空壳 Opportunity”覆盖原记录，导致 buyer/title 等字段丢失；
- 快照写入时无条件把 Run 置 frozen，与返回的 partial 冲突。

**修改**
- `store.record_observation` 新增 `claims` 参数，观察+原件+正文+claim+检查点同一事务；观察插入对 `(run_id, observation_id)` 幂等；claim 唯一索引去重。实现：[`../mca_harness/store.py`](../mca_harness/store.py) 483 行。
- 新增 `unread_observations` / `mark_observation_read` / `reset_failed_tasks`：续跑补读“已提交未产生证据”的观察，按来源重试失败任务。实现：[`store.py`](../mca_harness/store.py) 668/694/718 行；[`runner.py`](../mca_harness/runtime/runner.py) `_recover_pending_observations`（300 行）。
- 异常路径改为重新加载机会、只更新 `research_status/stage`，不再新建空壳；批次最终状态先确定再写快照。实现：[`runner.py`](../mca_harness/runtime/runner.py) `run_batch` 异常分支、`_freeze_snapshot`。
- 新增 `read_at` 观察标记，保证恢复幂等：[`../mca_harness/domain.py`](../mca_harness/domain.py) `ToolObservation.read_at`。

**验证**
- `AtomicEvidenceTests`：同一事务写入 claim，重复投递不重复计；恢复已提交未读观察并写检查点。
- `RuntimeResilienceTests.test_failed_tasks_are_requeued_for_resume`：失败任务重置为 queued。
- `RuntimeResilienceTests.test_error_path_preserves_opportunity_fields`：异常后 buyer/title 保留。
- `BatchStatusTests.test_batch_status_matches_db_and_snapshot`：返回状态、DB、快照 payload 一致。

### 2.5 S6：停止条件与预算

**修改**
- 新增停止原因：`S_REPEAT_SOURCE`（同源连续空/受限且无新增）、`S_CUTOFF_REACHED`（批次墙钟）、`S_BAN_STOP`（已核禁联）、`S_WINDOW_CLOSED`（本机会窗口终结）；`S_REPEAT_SOURCE` 由观察逐源状态统计触发。
- 预算：每机会 40 次请求、每批 2400 次、45 分钟墙钟、每机会 12 次模型调用、读原件 2/观察与 4/轮；模型调用前检查并记录，LLM 失败写 `llm_fallback`。
- 执行并发：每轮就绪任务用线程池，最多 `concurrent_tasks_max=2`；持久化按固定顺序，保证账本确定性。

**验证**：`test_batch_deadline_stops_with_cutoff_reason`；真实 live smoke 在预算耗尽时停止 `S_BUDGET`；离线批次计数不受影响。

**未闭合**：窗口截止日期未参与停止/排序；跨批次缓存与失效未做；重试仍为固定一次，无 `Retry-After` 退避。

### 2.6 S7：设备 4/5 分严格门槛与业务映射

**根因**：评分/核验调用 `check_level(... strict=False)`，4 分只要求版本+行号；设备映射 helper 未被报告调用。

**修改**
- 评分与核验统一 `strict=True`：版本一致、行号存在、该行有文档明示接口；5 分还需联合验证证据。实现：[`../mca_harness/decision/scoring.py`](../mca_harness/decision/scoring.py) 175 行、[`../mca_harness/evidence/verifier.py`](../mca_harness/evidence/verifier.py) 451 行。
- 报告 §6 增加设备映射全字段（产品线/型号、样品形态、载具、接口、软件/部署、文档页码、最弱环节、待核项），使用 `decision.device` 映射结果；工作簿保持原有设备行/版本列，不复制整张映射表。
- 配置 `rubric` 新增接口四层判断键/事实类（INT-L1–L4），报告输出接口四层核对表（缺层“待核”）。

**验证**：`StrictDeviceAndConflictTests.test_real_device_table_without_interfaces_cannot_support_anchor_four` 用真实设备表（无接口）构造 INT-BOTH-DOCS，核验拒绝；`test_reporting_deliverables.py` 验证设备映射/接口层/需求卡字段。

---

## 3. 中优先级问题修复明细

| 问题 | 修改 | 验证 |
|---|---|---|
| S8 异常路径数据损坏/状态不一致 | 异常只更新状态、不覆盖机会；最终状态先定后快照；错误注入测试 | `test_error_path_preserves_opportunity_fields`、`BatchStatusTests` |
| S9 冲突判定过粗/无裁决 | 冲突按“判断键+适用单元+发布日 ≤24 个月”分组；新增 `resolve-conflict` 记录复核人/理由并重算评分 | `test_cross_unit_opposite_claims_do_not_conflict`、`ConflictResolutionTests` |
| S10 合规执行 | 入库正文 PII 脱敏（手机号/邮箱）；`prune` 默认只检查、`--apply` 才删除且路径限制在 run 目录；`report_publish/claim_submit` 权限拒绝 | `test_store_redacts_private_contacts`、`test_report_publish_permission_is_enforced`、`RetentionApplyTests` |
| S11 业务交付物 | 报告 §2.1 采购决策角色、§3.3 URL/事件日/财年/抓取日、§3.4 来源类型/名称、§5 代表机会、§6 设备映射/接口四层/需求卡、§8.1–8.3 角色/试点卡/可追溯率；工作簿新增列 | `test_reporting_deliverables.py`（21 例） |
| S12 MCP 未接线 | `run --live --mcp` 可将 S03/S04 路由到 paper-search `search_papers`；fake client E2E；真实 MCP 握手 71 工具 | `FakeMcpE2ETests`、`mcp-probe` |
| S13 抽样/混合名单 | 批次级 100/20/4，按 track×主方向分层 + 两轨配额（演示 18/2）；单文件混合自动拆轨 | `IntakeFixesTests` |
| S14 预算/并发 | 请求/墙钟/模型/读原件预算；线程并发；截止停止 | 截止测试 + live smoke 的 `S_BUDGET` |
| S15 配置字段执行 | 阶段卡池、窗口映射、学术硬门槛、expected_facts 入任务；配置版本入 manifest | 配置加载测试 + 全量回归 |
| S16 报告/审计字段 | URL/事件日/来源类型/角色/行动字段；审计记录参数键摘要；未记录完整参数（仍部分） | 报告测试、E2E manifest |
| S17 LLM 失败静默 | 回退确定性规划器并写 `llm_fallback` 审计；测试无效输出/端点失败；真实模型未接 | `LlmFallbackTests` |
| S18 设备映射未接入 | 报告/工作簿使用设备映射与最弱环节 | 报告交付物测试 |
| S19 独立性回退过度合并 | 未修改，保留待评估 | STATUS 中列为低优先级 |
| S20 混合名单错误 | 混合单文件自动拆轨，错误路径不再触发 | `test_mixed_workbook_is_split_into_two_tracks` |

---

## 4. 代码、配置与测试变更清单

### 4.1 代码文件

| 文件 | 本轮主要变更 |
|---|---|
| [`../mca_harness/domain.py`](../mca_harness/domain.py) | `Opportunity.stage/site/角色字段`、`ToolObservation.read_at`、`DocumentVersion.identifiers/raw`、`Conflict.reviewer/resolution_reason`、新理由码 |
| [`../mca_harness/util.py`](../mca_harness/util.py) | `redact_pii`、`contains_pii`、`has_cjk`、`extract_deadline`、`extract_project_ref` |
| [`../mca_harness/store.py`](../mca_harness/store.py) | 单事务写 claim；观察幂等；`unread_observations/mark_observation_read/reset_failed_tasks/resolve_conflict/find_claim/find_conflict/next_opportunity_seq`；入库 PII 脱敏 |
| [`../mca_harness/runtime/runner.py`](../mca_harness/runtime/runner.py) | 六阶段机、自动读原件、原子证据、续跑恢复、窗口/截止/子机会、停止条件、预算、错误路径、快照状态 |
| [`../mca_harness/runtime/planner.py`](../mca_harness/runtime/planner.py) | 阶段卡池、作者/机构过滤、实体相关性校验、文档级读后提事实、LLM 失败标记 |
| [`../mca_harness/tools/registry.py`](../mca_harness/tools/registry.py) | 源级读原件路由 |
| [`../mca_harness/tools/connectors/openalex.py`](../mca_harness/tools/connectors/openalex.py) / [`crossref.py`](../mca_harness/tools/connectors/crossref.py) | 读原件正文含标题/日期/摘要；作者/机构过滤；provenance |
| [`../mca_harness/tools/__init__.py`](../mca_harness/tools/__init__.py) | MCP 优先来源注入 |
| [`../mca_harness/evidence/verifier.py`](../mca_harness/evidence/verifier.py) | strict 设备门；冲突按单元/时间 |
| [`../mca_harness/decision/scoring.py`](../mca_harness/decision/scoring.py) | strict 设备门 |
| [`../mca_harness/decision/tiers.py`](../mca_harness/decision/tiers.py) | 学术优先硬门槛；代表机会选择 |
| [`../mca_harness/ingest.py`](../mca_harness/ingest.py) | 批次级抽样函数、两轨配额、混合输入支持 |
| [`../mca_harness/app.py`](../mca_harness/app.py) | 批次级抽样/混合分轨；`--mcp`；`metrics/prune/resolve-conflict`；报告/工作簿权限；Prune 路径约束 |
| [`../mca_harness/cli.py`](../mca_harness/cli.py) | `run --mcp`、`prune`、`metrics`、`resolve-conflict` |
| [`../mca_harness/reporting/report.py`](../mca_harness/reporting/report.py) / [`workbook.py`](../mca_harness/reporting/workbook.py) | 角色/需求卡/设备映射/接口层/试点卡/代表机会/URL/工作簿列 |

### 4.2 配置版本变更

| 配置 | 旧版本 | 新版本 | 关键变更 |
|---|---|---|---|
| `rubric.v1.json` | 1.0.0 | **1.1.0** | 新增 INT-L1–L4 判断键/事实类、PAIN-TS-* 五时间戳 |
| `thresholds.v1.json` | 1.0.3 | **1.0.5** | 窗口意愿映射（1.0.3）、读原件/40 请求/2400 批次预算（1.0.4）、学术优先硬门槛（1.0.5） |
| `policy.v1.json` | 1.0.1 | **1.0.3** | 域白名单补全至 44 个域（含 doi.org、ccgp 等） |
| `report_map.v1.json` | 1.0.0 | **1.1.0** | 角色表、URL/事件日/财年、代表机会、设备/需求卡、试点卡、工作簿新增列 |
| `config/manifest.json` | — | 同步上述版本 | 批次冻结规则版本与配置摘要 |

### 4.3 测试变更

| 文件 | 用例数 | 说明 |
|---|---:|---|
| [`../tests/test_fixes.py`](../tests/test_fixes.py) | 29 | 审计修复回归（读原件、事务、续跑、窗口、严格设备、冲突、抽样、PII、权限、MCP、LLM、优先级、留存等） |
| [`../tests/test_reporting_deliverables.py`](../tests/test_reporting_deliverables.py) | 21 | 报告/工作簿交付物 |
| 既有测试 | 431 | 全部保留并通过；仅按新口径更新 1 条资格用例（学术名单姓名+单位可消歧） |

### 4.4 新增夹具/演示

| 项 | 说明 |
|---|---|
| `fixtures/demo_live_academic.csv` | 真实只读链路 smoke 的公开可检索实体验证输入；不是客户名单，不代表中文召回质量 |
| `runs/R-DEMO-LIVE` | 冻结的 live smoke 批次：10 任务/6 原件/2 候选/1 已核/1 条待验证；重跑需网络 |

---

## 5. 演示批次重建记录

三个批次均使用当前代码与当前配置重新生成（`runs/` 下已冻结，可离线重渲染报告）：

| 批次 | 输入 | 关键计数 | 产物 |
|---|---|---|---|
| [`R-DEMO-MAIN`](../runs/archive/R-DEMO-MAIN/reports/summary.md) | `dataset/materials_talent_roster_更新版.xlsx` + `dataset/材料领域主要企业名单.xlsx` | 1934 原始 = 1475 有效 + 373 重复 + 86 待澄清 + 0 不支持；批次级首查 **20（学术 18/产业 2）**；80 任务/观察；0 文档/0 事实（离线夹具不覆盖，未编造）；20 条待验证；160 条补证 | 八节报告×2、summary、xlsx、manifest（`traceability_issues=[]`） |
| [`R-DEMO-FIX`](../runs/archive/R-DEMO-FIX/reports/academic_report.md) | `fixtures/demo_academic.csv` + `fixtures/demo_industry.csv` | 4 对象/4 机会；16 任务/16 观察；2 原件；8 条已核事实；4 条待验证；32 补证；万华资格通过（2032.35 亿元/CNY/2025/合并）；物理所中标仅按背景记录 | 八节报告×2、summary、xlsx、manifest（`traceability_issues=[]`） |
| [`R-DEMO-LIVE`](../runs/archive/R-DEMO-LIVE/reports/manifest.json) | `fixtures/demo_live_academic.csv`（公开可检索英文实体） | 1 机会；10 任务/10 观察；6 原件；2 候选/1 已核；1 条待验证；8 补证；停止 `S_BUDGET` | 八节报告、summary、xlsx、manifest（`traceability_issues=[]`） |

重建方式（可复现）：

```powershell
# 离线批次
python -m mca_harness ingest --input fixtures\demo_academic.csv --input fixtures\demo_industry.csv `
  --track auto --cutoff 2026-11-25 --run-id R-DEMO-FIX
python -m mca_harness run --run-dir runs\R-DEMO-FIX
python -m mca_harness report --run-dir runs\R-DEMO-FIX

# 真实只读 smoke（需要网络；当前产物已冻结）
python -m mca_harness ingest --input fixtures\demo_live_academic.csv --track academic `
  --cutoff 2026-11-25 --run-id R-DEMO-LIVE
python -m mca_harness run --run-dir runs\R-DEMO-LIVE --live
python -m mca_harness report --run-dir runs\R-DEMO-LIVE
```

> 注意：`R-DEMO-MAIN` 的抽样结果从旧版的“40（20/20）”变为“20（18/2）”，这是批次级 100/20/4 口径修正后的结果；`R-DEMO-LIVE` 的外网命中会随上游索引变化，重跑结果可能不同，冻结批次本身仍可离线重渲染。

---

## 6. 验收结果（本轮）

| 验证项 | 命令/证据 | 结果 |
|---|---|---|
| 全量测试 | `python -m unittest discover -s tests -t .` | **481 例通过**（第一批验收基线），无失败/错误 |
| 覆盖率 | coverage 7.17.5，`--source=mca_harness` | **85%**（13,541 / 2,093 miss） |
| 自检 | `python -m mca_harness doctor` | `ok=true`，MCP 可用（paper_search 1.27.2 / protocol 2025-11-25 / 71 tools） |
| 验收场景 | `python -m mca_harness accept --suite acceptance` | 25 例，`ok=true` |
| 真实 MCP 探测 | `python -m mca_harness mcp-probe` | 握手/工具发现成功（71 工具，含 `search_papers`） |
| 报告可追溯性 | 三个批次 `reports/manifest.json` | `traceability_issues=[]` |
| 手工 live 链路 | `R-DEMO-LIVE` | 6 原件/2 候选/1 已核，证据可追溯率 100% |

覆盖率相对较低模块（后续补测方向）：`crossref.py` 67%、`util.py` 66%、`planner.py` 70%、`run_batch` 部分错误路径；`runner.py` 85%、`store.py` 89%、`openalex.py` 83%。

---

## 7. 文档更新

| 文档 | 更新内容 |
|---|---|
| [`../README.md`](../README.md) | 新能力、CLI（`--mcp/prune/metrics/resolve-conflict`）、批次级抽样、三演示批次、测试/覆盖率数字、已知边界 |
| [`ACCEPTANCE.md`](ACCEPTANCE.md) | 582 例清单、审计整改/报告产品化增量验收、三演示批次、live smoke、未测量项 |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 六阶段机、读原件/事务/续跑、窗口/子机会、strict 设备、预算/停止、已知边界 |
| [`CONTRACTS.md`](CONTRACTS.md) | 新字段/新账本 API/配置版本/报告交付物契约 |
| [`TRACEABILITY.md`](TRACEABILITY.md) | V2/技术设计条目更新为修复后实现；未实现项更新 |
| [`DATA_SOURCES.md`](DATA_SOURCES.md) | 读原件、作者/机构过滤、相关性校验、MCP 通道、条款边界 |
| [`../runs/README.md`](../runs/README.md) | 批次级抽样、续跑、`prune`、live smoke 说明 |

---

## 8. 记录保留与后续

- 本文件保留本轮审计的问题编号（S1–S20）、修复状态与证据；后续修改应继续在本文件追加“变更批次”，不要覆盖历史。
- 当前仍未闭合的问题、优先级与验收标准见 [`ARCHITECTURE-STATUS.md`](ARCHITECTURE-STATUS.md)。
- 本轮未做：`git commit`（仓库无 git）、真实客户数据运行、真实模型质量评估、正式业务效果标注；这些属于后续阶段，不应描述为已完成。
- 建议下一阶段：以受控影子试点方式，用真实名单小批运行 + 人工标注留出集，验证召回与误判，再决定是否扩展数据源/自动化程度。


---

## 9. 第二批：报告产品化改造（2026-11-25）

### 9.1 决策更新
产品定位改为：**单用户、单轮输入、批处理输出客观分析报告**。放弃 TUI/daemon 双进程、Session/多会话、通用 EventsBus、Web 前端；只保留 CLI 批处理；ReAct 默认开启、LLM 端点可选，未配置时自动回退。

### 9.2 本批修改
| 方向 | 修改 | 证据 |
|---|---|---|
| 上下文装配 | 新增 `runtime/context_budget.py`：预算、分层、文档/观察/事实选择、裁剪标记、固定 provenance；`LlmPlanner` 和 `ReActPlanner` 都改用预算化上下文，确定性 planner 不受影响 | `tests/test_agentic.py::ContextBudgetTests`、`LlmPlannerContextTests` |
| 受控 ReAct | 新增 `runtime/react.py`：ReAct 只做 planner 策略；动作/卡号/文档 ID 严格校验；无效输出一次修复→回退；工具错误进入提示 | `ReActPolicyTests` |
| 工具韧性 | runner 单任务有界重试、来源连续失败熔断、任务失败不抛穿批次；配置 `thresholds.tool_resilience` | `ToolResilienceTests` |
| 客观报告 | 新增 `reporting/analysis.py`（结论三态/证据 ID/限制/校验）与 `reporting/publish.py`（八节/证据 ID/占位符/摘要校验） | `tests/test_analysis.py`（30 例）、`PublicationTests` |
| 发布门 | `app.generate_reports` 发布前执行 Markdown 与分析校验；失败拒绝发布；manifest 记录 `validation` | `test_reporting`、`test_acceptance`、`PublicationTests` |
| 结构化日志 | `store.list_event_rows` + `reports/run_journal.jsonl` + `reports/metrics.json`；新增 `mca journal` | `PublicationTests` |
| CLI/config | `thresholds 1.0.8`：`agent.react_enabled=true`（默认 ReAct）、`context`/`tool_resilience`；`mca run --no-react` 关闭；`--react` 强制并要求模型配置；`--llm` 仅配合 `--no-react` 用普通 LLM planner | 配置加载与全量回归、`ReActDefaultTests` |

### 9.3 演示批次
三个批次已用当前代码/配置重建或重发布，均生成 `analysis.json/.md`、`run_journal.jsonl`、`metrics.json`，manifest 发布校验通过：
- `R-DEMO-MAIN`：20 机会 / 80 任务 / 0 证据 / 160 缺口；
- `R-DEMO-FIX`：4 机会 / 2 原件 / 8 已核；
- `R-DEMO-LIVE`：1 机会 / 6 原件 / 1 已核（重发布；真实证据冻结）。

### 9.3.1 ReAct/上下文相关参数位置
- 默认开关/动作数/修复次数：`config/thresholds.v1.json` → `agent.react_enabled / max_actions_per_round / repair_attempts`；
- 上下文预算：`config/thresholds.v1.json` → `context.*`（`max_chars` 等）；
- 工具韧性：`config/thresholds.v1.json` → `tool_resilience.max_attempts / circuit_breaker_failures`；
- 模型预算：`config/thresholds.v1.json` → `budgets.model_calls_per_opportunity`；
- 模型端点：环境变量 `MCA_LLM_BASE_URL / MCA_LLM_API_KEY / MCA_LLM_MODEL`（`runtime/planner.py` `LlmConfig.from_env`）；
- `.env`：仓库根 `.env`（CLI 自动加载，模板 `.env.example`，已 gitignore）；`MCA_ENV_FILE` 可指定其他路径；`doctor.llm` 可验证；
- 选择逻辑：`mca_harness/app.py` `run_batch`（默认读 `agent.react_enabled`，显式 `use_react` 覆盖，未配置模型时回退并写 `agent_fallback` 审计）；
- CLI：`mca_harness/cli.py` → `run --react / --no-react / --llm`；
- ReAct 策略实现：`mca_harness/runtime/react.py` `ReActPlanner`；上下文装配：`runtime/context_budget.py`。

### 9.4 本批未做/后续
- ReAct 只做 fake transport 策略测试，未做真实模型影子评估；
- token 预算为字符启发式，未接 tokenizer；
- 报告校验是结构/证据级，不做自然语言语义审稿；
- 工具重试/熔断为进程内状态，跨批不共享；
- 只读 worker/Subagents、后台 job supervisor 仍为 P2 可选，未实现。


---

## 10. 第三批：事件总线与终端进度（2026-11-25）

### 10.1 背景
原实现的“事件”只是 `store.log_event` 自由字符串审计记录，没有类型约束、没有总线、没有实时终端反馈；
模型调用/工具执行时观察者只能等最终 JSON。用户要求：
1) 多引入异步/非阻塞观察；
2) 固定事件类型；
3) 终端实时显示 Agent 步骤、工具、反馈；
4) 保持 AgentLoop 内部干净，外部由 StdoutPrinter 订阅。

### 10.2 本批修改
| 方向 | 修改 | 证据 |
|---|---|---|
| 固定事件类型 | 新增 `mca_harness/events.py`：`EventType(str, Enum)` 覆盖批次/阶段/规划/模型/工具/观察/核验/冲突/窗口/缺口/评分/报告；`Event` 为 frozen dataclass；`Store.log_event` 对未知类型抛错 | `tests/test_events.py::EventTypeTests`、`StoreEventTests` |
| 事件总线 | 新增 `EventBus`：线程安全订阅、同步扇出、订阅者异常隔离；`Store.log_event` 审计提交后发布 | `EventBusTests` |
| 终端进度 | 新增 `mca_harness/printer.py::StdoutPrinter`：有界队列 + 后台 daemon 线程，格式化输出 stderr，不阻塞 runner；CLI `run --progress/--no-progress`，交互终端默认开启 | `StdoutPrinterTests`、CLI 参数测试 |
| 模型/工具可观测 | printer 等待心跳 + runner 新增 `MODEL_CALL_STARTED/FINISHED`、`TOOL_CALL_STARTED` 事件（含耗时、动作数、工具、来源、query 截断）；不记录 prompt/CoT/凭证 | `ReActRunnerIntegrationTests` 事件断言、`AppEventBusIntegrationTests` |
| 非阻塞/异步边界 | 事件发布/打印后台消费；工具调用线程池并发；LLM/HTTP 仍同步（明确未完成 async I/O） | 文档 §11.4、STATUS §9.6 |

### 10.3 为什么没有引入 Pydantic
- 当前运行时的核心约束是 stdlib-only，保证冻结批次可在裸 Python 环境重放；
- 固定事件名 + frozen dataclass + `coerce` 已达成本次目标（稳定字符串常量、校验、可序列化）；
- 若未来增加 HTTP/SSE/daemon 事件 API，建议在**传输边界**使用 Pydantic，而不是把依赖放进
  evidence ledger/runner。若要求核心也使用 Pydantic，需要重新评估依赖与部署策略。

### 10.4 事件类型分组（固定字符串）
- 批次/机会：`run_created, batch_start, batch_end, opportunity_start, opportunity_error, resume_recovery`
- 阶段/规划：`stage_transition, plan_proposed, plan_rejected, review_requested, llm_fallback, agent_fallback`
- 模型/工具：`model_call_started, model_call_finished, tool_call_started, tool_error, observation, read_planned, source_circuit_skipped`
- 核验/证据：`claims_verified, claim_submit_denied, conflict, conflict_resolved`
- 窗口/生命周期：`window_event, window_event_unmatched, window_ambiguous, window_deadline, followup_opportunity`
- 评分/报告/治理：`gaps, gap_error, evaluate_error, tier_error, score, reports_rendered, retention_applied`
完整定义以 `mca_harness/events.py` 为准。

### 10.5 验证
- 全量测试：**544 例**通过（较前批新增 `tests/test_events.py` 8 例）；
- 覆盖率：约 85%（13,541 / 2,093 miss）；
- 事件总线集成测试验证 `app.run_batch` 发布 `batch_start/batch_end/score/tool_call_started`；
- 终端打印测试验证阶段/工具/核验/评分行格式，且后台线程不阻塞。


---

## 11. 第四批：异步运行时、可取消 LLM 与能力显式化（2026-11-25）

### 11.1 背景
此前 LLM/HTTP 仍用同步 `urllib`，runner 会在模型调用期间阻塞；EventBus/Printer 只解决“看不到状态”，
没有解决“无法超时/取消/隐藏同步阻塞”。本批按用户要求先完成第一层：把隐式问题显式化。

### 11.2 修改
| 方向 | 修改 | 证据 |
|---|---|---|
| AsyncRuntime | `runtime/async_runtime.py`：后台 asyncio loop、CancellationToken、RunCancelled、超时/取消/关闭 | `tests/test_async_runtime.py::AsyncRuntimeTests` |
| Async HTTP | `tools/async_http.py`：HTTPS/HTTP1.1、Content-Length/chunked、响应上限、chunk 回调、超时/取消 | `AsyncHttpClientTests` |
| LLM 异步 | `LlmPlanner._chat` 改用 AsyncRuntime/AsyncHttpClient；`close()/cancel()`；超时/HTTP 错误转 ConfigError，取消向上抛 | `LlmAsyncTransportTests` |
| runner 取消 | `ResearchRunner(cancel_token)`；边界检查；`S_CANCELLED`；`run_cancelled`/`model_call_cancelled` 事件；已提交证据不回滚 | `RunnerCancellationTests`、`test_events` |
| CLI | SIGINT → token.cancel；`--progress` 显示等待/取消；`--no-progress` 关闭 | 手动 + parser 测试 |
| 能力显式 | BaseConnector `transport/cancellable/supports_stream/timeout`；注册表 snapshot 与 `Run.tool_capability_snapshot["runtime"]` 记录；`doctor.llm` 标记 async | `CapabilityFlagTests` |
| 文档 | README §3.3 全新“异步运行时、取消与能力声明”；架构/契约/状态同步 | 本文件 + README |

### 11.3 未完成/边界
- 工具连接器（OpenAlex/Crossref/HTTP/MCP）仍同步，只是显式 `cancellable=false`；
- AsyncHttpClient 无代理/重定向/HTTP2；超时/取消只在异步传输层，不保证同步工具立即释放底层 socket；
- LLM 流式 token 未启用（客户端 chunk 回调已预留，`supports_stream=false`）；
- 多模型并发/限流调度未实现；
- 真实智谱 API 未在本批做联网验证（用本地 asyncio HTTP server 模拟；`.env` 已配置）。

### 11.4 验证
- 全量测试：**582 例**通过（新增 `tests/test_async_runtime.py` 12 例）；
- 覆盖率：约 85%（13,541 / 2,093 miss）；
- 异步测试覆盖：取消 2 秒内生效、超时、chunked 流、LLM `_chat` 本地 mock、runner `S_CANCELLED`、能力标记。


---

## 12. 第五批：模型调用预算修复与 FlashX 实测（2026-11-25）

### 12.1 修复
- 原实现只在每轮 `propose_actions` 后增加一次 `model_calls`，阅读 `propose_claims` 与 ReAct 修复重试未计数；
- 新增 `LlmPlanner.set_model_call_hook`：每次真实 `_chat` 调用前计数/检查；超限抛 `ModelBudgetExceeded`，runner 以 `S_BUDGET` 停止并写 `model_budget_exceeded`；
- `LlmConfig.from_env` 支持 `MCA_LLM_TIMEOUT`（默认 30s）；`.env` 当前设为 90s；
- `ReActPlanner` 的 repair 调用同样经过 hook。

### 12.2 实测
- `glm-5.3-flashx` 存在且鉴权通过（HTTP 200）；简单 planner JSON 约 3.03s；
- 真实单机会 ReAct（offline registry，`.env` flashx，timeout 90s）：
  - 4 次真实模型 HTTP 调用被预算准确计数（`model_calls=4`）；
  - 规划 115s 后返回 2 个动作但未通过 card/schema 校验，fallback；
  - 第二轮规划 48s 返回 3 个动作，但卡片预算已耗尽，`plan_rejected`；
  - 阅读 63s 未产出合法 claims，fallback；
  - 总耗时约 228s，单机会最终 `S_BUDGET`，证据 1 份/2 claim/2 accepted；
- 结论：FlashX 连通性和简单 JSON 输出正常，但当前 prompt/context 下真实 ReAct 延迟高、动作/claim 格式不稳定，暂不适合作为生产默认；保留为实验配置。

### 12.3 验证
- 全量测试 **582 例**通过；新增 `ModelCallAccountingTests` 2 例；
- 覆盖率约 85%（13,541 / 2,093 miss）。


---

## 13. 第七批：首轮规划覆盖、Q05/Q06 与任务排空（2026-11-26）

### 13.1 发现的真实缺陷
- `thresholds.budgets.cards_per_opportunity_first_round=2` 且 `cards_limit=second+targeted=4`，导致首轮 only Q01/Q02，Q05 不可见；
- ReAct 模型可只返回 Q26/Q03，宿主没有补齐 playbook 首轮卡；
- `_execute_ready_tasks` 每轮只执行 `concurrent_tasks=2` 一批，Q01/Q06 等任务保持 queued，停止条件先触发；
- Q06 原为“真实自动化基础”，未包含学生/团队状态；
- Q05 无 project_ref 时模板为空，未能用“PI+单位”作为项目/团队查询。

### 13.2 修复
- 首轮 6 卡（Q01–Q06），`cards_limit=8`；Q06 扩展“团队/学生/研究助理”查询与 expected_facts；
- 新增 `_ensure_first_round_coverage`：模型窄计划自动补 playbook 首轮卡，写 `plan_coverage_merged`；
- `_execute_ready_tasks` 循环排空所有 ready 任务，再进入 verifying/gap_check；
- Q05 无 project_ref 时用“姓名+单位”生成查询；
- 新增测试 `AcademicCoverageTests`、`HostCoverageTests`。

### 13.3 真实封东来复测（R-FENG-DONGLAI-V2）
- 任务 13（含 Q01–Q06 和读原件），观察 13，文档 6；
- Q05/Q06 均已实际执行：Q05 blocked（S05/S06 manual），Q06 unknown_empty（S03 empty，S25/S27 manual）；
- 仍未得到国自然项目号/经费、学生/团队状态；**来源能力缺口未解决**，不是模型调用预算问题；
- 模型状态：`http_calls=9`、`llm_fallback=2`、8 次提案；claims 0；status partial；
- 全量测试 **582 例**通过；覆盖率 85%（13,541 / 2,093 miss）。

### 13.4 下一步（未在本批实现）
需要新增公开连接器/人工复核通道：
- NSFC kd.nsfc.cn 或公开结题成果/单位公示；
- 高校院系/课题组主页（学生、研究助理、团队分工）；
- 共享仪器平台；
并把这些来源纳入 policy 域白名单、授权与审计。仅增加 prompt/card 不能把 manual 来源变成真实数据。


### 13.5 报告可读性改造（第八批）
- 分轨八节报告前新增 `## 0. 执行摘要（先看这一页）`：
  - 一句话结论（机会数/正式分/已核事实/原件数）；
  - 机会速览（对象、执行单元、档位、分数、覆盖率、已核事实、关键缺口、下一步）；
  - 来源与阻塞（只按实际 observation 状态分类，避免把 S03 自动源误列为 manual）；
  - 建议阅读顺序。
- `summary.md` 新增 `## 0. 一眼结论（先看这一页）`、机会速览、来源与阻塞、阅读顺序；仍保留原 1–4 节供发布校验。
- 报告仍保留八节审计明细和原有 claim/document 可追溯性，不删证据。
- 全量测试 **582 例**通过；覆盖率约 85%（13,541 / 2,093 miss）。


---

## 14. 第八批：Crossref 作者字段检索（2026-11-26）

### 14.1 问题
封东来 V2 的 Q02/Q03 把整段中文 query 原样交给 Crossref，返回 6 篇与凝聚态物理无关的教育/工程/艺术论文；`author_name/institution` 只在 params 里，没有被连接器使用。

### 14.2 修改
- `CrossrefConnector._identity_filters`：从 `filters.author_name/institution` 或 `entity.canonical_name/primary_unit` 生成作者/机构；
- `_search_url`：
  - 作者存在时使用 `query.author`，并让 `query=author` 做作者定向检索；
  - 英文/ASCII 机构可用 `query.affiliation`；中文机构不强制该参数（Crossref 常返回 0），保留在上下文中；
  - 无作者时才使用完整 query；
- `_identity_matches`：对 Crossref 返回作者名做后过滤，兼容 `"Donglai 东来 Feng 封"` 这类中英混合姓名；不匹配的作者结果直接丢弃，不再进入读原件。

### 14.3 实测
- 直接 live probe：`封东来` + `中国科学技术大学` → 相关结果 1 条（“Opportunities of Advanced Physical Studies at the Hefei Advanced Light Facility”，DOI 10.1088/0256-307x/41/3/037303）；
- V3 实际 live 批：读取 1 份相关原件，而不是 6 篇无关文献；但 FlashX 阅读调用仍超时/无 JSON，claims 仍为 0；
- 说明：检索噪声已显著下降；下一瓶颈是 **模型阅读稳定性 + Q05/Q06 manual 来源**。

### 14.4 验证
- 新增 3 例 Crossref 作者/机构字段测试；
- 全量测试 **582 例**通过；覆盖率约 85%（13,541 / 2,093 miss）。


---

## 15. 第九批：中文网页搜索适配器（实验，2026-11-26）

### 15.1 新增
- `mca_harness/tools/web_search.py`：
  - `BochaSearchProvider`：`api.bocha.cn/v1/web-search`，Bearer 鉴权，解析 title/url/summary/date/site；
  - 统一 `SearchHit`；401/403→`SearchAuthError`，429→`SearchRateLimitError`，其他→`SearchUnavailableError`；无 Key 不静默返回空。
- CLI：`mca web-search-probe --provider bocha --query ... --count N`；
- `.env.example` 增加 `BOCHA_API_KEY` 占位；
- 7 例离线测试（假 transport，不访问网络）。

### 15.2 边界
- 目前只完成“发现适配器 + 探针”，**尚未**接入 `search_records` 卡片路由、URL 读取策略和证据账本；
- 博查已实测湖南样本召回；另一通用搜索候选的官方来源/相关性较弱，已移除其 API 与设计；
- 搜索摘要不能作为证据；下一步必须用官方原文/附件走 `read_document` 后再进 claim/verifier。

### 15.3 验证
- 全量测试 **582 例**通过；
- 覆盖率约 84%（13,541 / 2,093 miss）。


## 16. 第十批：博查发现层与主体相关性门槛（2026-11-26）

### 16.1 真实批次暴露的问题
R-FENG-BOCHA 中 S29 已返回 10–12 条结果，但自动读取了：
- 中科大科研项目经费管理办法（非具体项目）；
- 北京化工大学“团队成员”（单位错误）；
- 清华大学高等研究院“凝聚态物理”（非目标人物）；
- 一篇相关论文 + 404/502 各一；
claims 仍为 0，stop=`S_REPEAT_SOURCE`。

### 16.2 修复
- `BochaSearchConnector` 增加主体相关性门槛：
  - 标题/摘要必须命中对象姓名；或命中单位且包含项目/团队关键词；
  - 官方域加分但不单独决定；
  - 不相关页面不进入 `ObservationItem`，不消耗读原件预算；
  - 全被过滤时返回 empty 并在 request 中记录 `relevance_filtered`。
- Q05 无项目号时查询加入“国家自然科学基金 项目”语料；
- Q06 查询模板加入 `{name}`（封东来）与课题组/研究生/团队词；
- 新增博查相关性测试。

### 16.3 验证
- 全量测试 **582 例**通过；
- 覆盖率约 85%（13,541 / 2,093 miss）。


### 16.4 追加：主体相关性门槛与二轮编号查询
- 博查命中先按对象姓名/单位/项目团队词做相关性过滤；官方域但无关的学校财务页、其他高校团队页不进入读原件；
- 从博查 snippet 中抽取 `2025JK2013` 这类项目编号或 8 位批准号，自动生成 Q05 `search_records` 二轮精确查询；
- Q05 无项目号时补“国家自然科学基金 项目”，Q06 模板加入 `{name}`；
- 新增 `FollowupQueryTests` 与博查相关性测试；
- 全量 **582 例**通过；覆盖率约 85%（13,541 / 2,093 miss）。


### 16.5 复测现状与拒绝候选日志
- R-FENG-BOCHA-V2：11 任务/11 观察/1 文档/0 claims，Q05 的 S29 命中 10 条但 `relevance_filtered=10`；
- Q06/Q26 的 S29 命中被 `x-mol.com / cxppw.net / zgdfzk.com` 域白名单拒绝；
- 博查适配器现在在 request 中记录 `relevance_rejected`（标题/URL/原因），用于下一轮调门槛和查询，不记录全文；
- 下一步需用 V2 的拒绝清单改进 Q05/Q06 官方定向查询，并修模型阅读稳定性。


### 16.6 综合执行报告 report.md
- `mca run` 现在默认自动生成 `reports/report.md`，不需要再单独执行 `mca report`（`--no-report` 可关闭）；
- 报告整合：
  - 总体分析（有/没有可核事实，为什么不足）；
  - run 状态、模型调用/耗时/超时/fallback；
  - 每个任务的 query/来源/状态/停止原因；
  - 每个观察的逐源状态、命中数、错误；
  - 博查 `relevance_rejected` 候选（标题/URL/原因）；
  - 命中样例、已读原件、claims、缺口与下一步；
- `reports/report.md` 已为 `R-FENG-BOCHA-V3` 生成；V4 会带拒绝明细；
- 全量 **582 例**通过；覆盖率约 84%（13,846 / 2,161 miss）。

## 17. 技术设计复验与真实链路整改（2026-11-28）

- 学术 Q01 新增博查官方身份发现。PowerShell 学术输入可补官方主页，读原件时沿用域名、预算和证据门。项目编号补查按目标姓名与明确编号筛选，在可执行轮次建任务。
- 巨潮年报以证券代码查找并核对发行人。营收从当前财年的原表合计行提取。保留新 PDF 的物理页界，核实明确页码与引文。网页原件在提交阅读前脱敏。
- 核验器补了计算与实物、预约与实测等待、项目负责人、分红与预算、披露与意愿误归的回归。采购 Q15 需要采购人与项目或包号；后续机会编号来自原引文。断点可续未执行完的轮次。
- 置信度按实际支撑锚点的事实计算。高档设备核验绑定同版本同设备行。按名单明确登记一期必需模块时，集成分取最弱一项；未核模块保留缺口。
- 全量 631 项通过。真实输出、冻结重放与未测业务指标见 [技术设计复验](ACCEPTANCE.md#8-技术设计复验2026-11-28)。

## 18. 受限来源移除与接入手册（2026-11-30）

- 移除 S06（国家科技管理信息系统）、S12（国家企业信用信息公示系统入口）、S13（国家知识产权局专利检索）、
  S17（CNAS 认可查询）、S23（SAM.gov）、S26（Materials Project）：这些入口需登录、实名、验证码或
  授权账号，无法直接取得可核信息；删除后 Q01/Q05/Q08/Q10/Q13/Q15/Q20/Q25/Q26 仍有其他来源。
- 同步删除 `config/sources/sources.v1.json` 的 6 条登记与 `config/cards/cards.v1.json` 的引用；
  加载器 `REQUIRED_SOURCE_IDS` 改为 S01–S28 中保留的 22 个编号（S29 仍为扩展编号，不作基线要求）。
- `config/policy.v1.json` 移除仅服务这 6 个来源的允许域（cnas、cnipa、materialsproject、gsxt、
  sam、service.most、app.www），来源总数 36、允许域 59。
- 新增 [`SOURCE_ACTIVATION.md`](SOURCE_ACTIVATION.md)：说明剩余公开入口怎么接、缺什么凭据、按什么顺序做。
- 加载校验：`load_config('config')` 输出 `26 36` 与 `Q01 Q26`，无异常。

## 19. 公开入口全自动化（2026-11-30 二次调整）

- 18 个公开入口（S01、S02、S05、S07、S09、S10、S14–S16、S18–S22、S24、S25、S27、S28）从
  `manual` 改为 `web_discovery`：由博查按来源 `query_template` 自动检索，登记域优先，非登记域
  只在命中来源关键词时保留为替代线索（`identifiers.substitute=open_web`），随后自动 `read_document`
  读正文并交给阅读角色抽取，不再有“人工复核”分支。
- `bocha.py` 增加来源模板/关键词门控/替代标记，`snippet` 上限 500→1200；`manual.py` 改为
  “无可用自动通道、记缺口并给重试条件”，报告标签由“人工/受限来源”改为“未自动取得来源”。
- `config/sources/sources.v1.json` 版本 2.13.0；18 个来源补 `supports.query_template`、
  `query_hints`、`per_source_limit=8`、`search_mode=open`；`thresholds` 升 1.0.9，
  每机会请求 40→60、批次 2400→3600，读原件 2/4→3/6，让更多公开正文进入阅读角色。
- 新增 `OpenDiscoveryTests`（来源模板 + 官方域替代）；全量 765 项通过（3 跳过）。
- [`SOURCE_ACTIVATION.md`](SOURCE_ACTIVATION.md) 重写为自动化/API 升级手册；`DATA_SOURCES.md` 第 2.2
  节改为“自动发现与替代”。

## 20. 低召回整改 P0（2026-11-30 三次调整）

背景：批次 `R-AGENT-20261130-133402-b8471850`（姚裕贵 / 北京理工大学）只产出 6 份原件、7 条已核事实、
0 个正式分，且 104 秒即因 `S_NO_NEW_FACT` 停止；诊断见 [`低召回诊断.md`](低召回诊断.md)。以下五项为 P0 整改。

- **查询卫生 `runtime/query_guard.py`（新增）**：发出前去掉渲染失败的空槽位（`“”`、`""`、`（）`、
  `{sample}` 等）、合并重复空白；查询缺对象名时补规范名（中文查询）或拉丁别名（英文查询），中文查询缺单位
  时补单位；修补后仍为空则整条动作判 `P_ACTION_INVALID:query_empty` 并让规划器换卡，不再空跑。
  接入点在 `runtime/runner.py` 的 `_build_task` → `_sanitize_query`（模型与启发式规划共用同一收口），
  改写记录为 `query_sanitized` 事件。
- **停止条件 `runtime/stop_rules.py`（新增）**：`stop_conditions.no_new_fact_rounds` 此前从未被读取
  （实际等价于"第 1 轮起任一轮无新增已核事实即停"）。现在按配置计数，且"进展"改为
  **新增已核事实 或 新增去重候选 URL**；首轮与未执行任务的轮次不计入连续数，连续数写入检查点
  （`state.stale_rounds`）支持续跑。轮末写 `round_progress` 事件（accepted_delta / new_leads / stale_rounds）。
- **卡池预留 `runtime/context.py`**：新增 `first_round_issue_limit()` 与 `thresholds.budgets.first_round_reserve_cards`
  （默认 2）。首轮不再一次发完 Q01–Q06，而是发 4 张；被预留的卡在补查轮按
  "缺口卡 → 首轮预留卡 → 其余补查卡" 顺序重新可用，`plan_coverage_merged` 事件新增
  `deferred_to_followup` 字段。
- **单位级线索口径 `tools/connectors/bocha.py`**：新增 `UNIT_SCOPE_CARDS`（Q03/Q04/Q05/Q14/Q15/Q16/Q26）。
  这些卡找的是单位级证据，允许"单位命中 + 主题词"的官方页面进入候选池，并打
  `identifiers.candidate_scope`（`named_group_lead` / `institution_lead`）；身份与方法类卡仍要求命中本人。
  `candidate_scope` 经 `ReadRequest.candidate_scope`（`tools/base.py`）→ `tools/registry.py` →
  `tools/reader.py` 落到 `DocumentVersion.identifiers`。
- **核验护栏 `evidence/verifier.py`**：`institution_lead` 原件不得单独支撑 `pain` 维度结论，命中时转
  `R_REVIEW_REQUIRED`（"单位级线索：原件未指向本人"），避免把单位的问题算到个人头上。
- **被拒候选导出 `reporting/rejections.py`（新增）**：`reports/rejected_candidates.csv`
  （`task_id,source_id,title,url,reason`，UTF-8 BOM，原子替换）。`app.generate_reports()` 在发布后调用，
  文件名写入 `reports_rendered` 事件；导出失败记 `rejected_candidates_failed` 但不阻断报告。
  `bocha.py` 的 `relevance_rejected` 明细补 `source_id`。
- **新事件登记 `events.py`**：`query_sanitized`、`round_progress`、`rejected_candidates_failed`
  （`EventType` 是封闭枚举，未登记会抛 `ValueError`）。
- **配置升级**：`thresholds` 1.0.9 → 1.1.0，`stop_conditions.no_new_fact_rounds` 1→2、
  `max_empty_rounds` 1→2，`budgets.first_round_reserve_cards=2`；`manifest.json` 版本同步。
  旧批次仍按其 `config_snapshot` 复现，不受影响。

### 20.1 回归（同一输入、同一截止日、live）

| 指标 | 整改前 R-AGENT-…133402 | 整改后 R-REG2-…142335 |
|---|---:|---:|
| 任务 / 观察 | 15 / 15 | 16 / 16 |
| 候选条目 | 57 | 59 |
| 已核事实 | 7 | **10** |
| 读到的原件 | 6 | 7 |
| 七维覆盖 | 20% | **40%** |
| 分数区间 | 4–84 | **16–76** |
| `target_name_missing` 拒绝数 | 30 | **22** |
| 查询修补次数 | — | 3 |
| 补查轮实际执行 | 0 | 2 |
| 停止原因 | `S_NO_NEW_FACT` | `S_BUDGET` |

- 被修补的正是事故查询：Q03 `"北京理工大学" 自动进样…`、Q04 `"北京理工大学" "" 预约/送样…`、
  Q14 `北京理工大学 物理学院 仪器设备 采购意向 公告`。
- 第一次回归（R-REG-…142054，未含 Q14–Q16 口径）为 10 条已核 / 30% 覆盖；两次回归都从
  `S_NO_NEW_FACT` 变为用尽预算，说明差异来自"敢继续查"，不是单次运气（模型规划本身有波动）。
- `rejected_candidates.csv` 在两次回归中均生成（22 行 / 31 行）。

### 20.2 测试

- 新增 `tests/test_p0_hardening.py`（17 例）：查询卫生、卡池预留、停止规则、单位级口径、配置接线。
- 调整 `tests/test_agentic.py` 两例以匹配新契约（首轮 4 张 + 预留卡在补查轮出现）。
- 全量 `python -m unittest discover -s tests -t .`：**734 例，1 失败 + 20 错误，均为
  `ModuleNotFoundError: No module named 'openpyxl'`**（可选依赖 `excel` 未安装，报错集中在 workbook/
  ingest 用例，与本次改动无关）；其余全部通过。

## 21. 卡片失败处置 P0.5（2026-11-30 四次调整）

问题：一张卡只要建过任务，`check_action` 就永久拒绝（`P_DUPLICATE_TASK:card_already_tried`），
`available_cards` 也把它过滤掉；`_execute_tasks` 只在**抛异常**时重试一次。于是"零命中/来源不适配"
与"来源不可用"被同等对待，一次空查询就永久损失一个证据维度，规划器既看不到失败原因也没有合法重试动作。
回归批次 `R-REG2-…142335` 中 Q07（全被相关性过滤）、Q02（`OPEN_PAPER_NOT_FOUND`）、
Q14（3 个来源 `P_POLICY_DENIED`）都是这么作废的。

- **失败分类 `runtime/retry_policy.py`（新增）**：`classify_failure()` 把观察分成
  `retry_same`（异常/限流/超时）、`retry_new_query`（零命中/无可核对全文/空 partial）、
  `switch_source`（来源拒绝但非结构性）、`give_up`（配额/授权/策略/熔断/无全文入口），并给出中文提示。
  `build_card_states()` 生成逐卡状态：试过几次、上限、是否已可用、上次状态/停止原因/查询、重试口径与提示。
- **可选集合**：`PlanningContext.card_states` 进入规划上下文；`pack_planning_context` 新增 `card_state`；
  `react.py` 的 `_parse_actions` 允许 `retry∈{retry_same,retry_new_query,switch_source}` 的卡重新入选，
  system prompt 增加对应规则（重试须换 `params.query` 或 `sources`）。
- **闸门**：`check_action` 不再按"是否试过"拒绝，而按 `budgets.card_attempts_max`（默认 2）判
  `P_BUDGET_EXHAUSTED:card_attempts`；完全相同参数仍由 `_build_task` 去重——但只在**上次已产出可用观察**时去重，
  失败/零命中的同参任务允许以 `query_version+1` 重发。
- **预算**：新增 `runner._record_card_once()`（6 处调用点），卡只在**首次发出**时计入卡预算；
  重试只消耗请求次数，避免一张卡的失败吃掉 1/8 的机会预算。
- **宿主确定性重试**：`_queue_transient_retries()` 每轮把 `retry_same` 的任务原样重排（上限 2 个/轮，
  且该卡已有可用观察、已排队、或达到尝试上限时不排），写 `card_retry_planned` 事件。
  零命中不原样重排——必须换查询，由规划器按 `card_state` 重写。
- **配置**：`thresholds` 1.1.0 → 1.1.1，`budgets.card_attempts_max=2`；`manifest.json` 同步。
- **测试**：新增 `tests/test_retry_policy.py`（17 例：分类表、逐卡状态、闸门、同参去重、卡预算、
  临时性重排队、ReAct 可重选）。全量 750 例，1 失败 + 20 错误仍全部为缺 `openpyxl`，与本次改动无关。

未做：启发式规划器不会自行改写查询做 `retry_new_query`（只做确定性的 `retry_same`）；
失败提示的自动改写（如"相关性过滤占比高 → 放宽 candidate_scope"）留到 P1。

## 22. 2026-12-03 至 12-04 学术原件检索与 Chainlit 会话

评估范围为用户提供的同一对象。来源卡、判断键、评分量表和请求上限沿用现有配置。以下记录基于当前工作树与 Git 基线 `853bbba` 的差异，以及旧批次账本和独立回归验证。

| 步骤 | 触发问题与实际修改 | 核对入口 |
| --- | --- | --- |
| 1. 按发布方发起项目检索 | 以姓名和单位核实项目角色。国家项目、国自然和地方项目分别查对应入口。地方项目缺具体名称时，先查立项和配套资金清单。依托单位官网与发布方公告均可提供下一轮定位线索。 | [`bocha.py`](../mca_harness/tools/connectors/bocha.py)、[`regional_projects.py`](../mca_harness/tools/connectors/regional_projects.py)、[`registry.py`](../mca_harness/tools/registry.py) |
| 2. 团队页回读与项目号追查 | 基金检索曾命中依托单位官网，回读却继承基金发现来源的元数据级别。现在以公开官网的正文回读路径登记，保留发现来源。由可核对的本人项目号触发后续检索，按资助方及依托单位核对角色、金额和口径。 | [`runner.py`](../mca_harness/runtime/runner.py)、[`academic_seeds.py`](../mca_harness/runtime/academic_seeds.py)、[`test_academic_grant_recovery.py`](../tests/test_academic_grant_recovery.py) |
| 3. 按机构查采购 | 学术采购按采购单位与设备或项目查找，保留正式发布方和公告类型。当模型只选择不适用的产业来源时，保留一次学术采购入口。机构公告先作为机构线索，个人或课题组归属须由对应原件核实。已有项目精确路径优先。 | [`bocha.py`](../mca_harness/tools/connectors/bocha.py)、[`registry.py`](../mca_harness/tools/registry.py)、[`verifier.py`](../mca_harness/evidence/verifier.py)、[`test_web_search.py`](../tests/test_web_search.py) |
| 4. 网页输入与入库 | 普通姓名加单位曾被整串保存为姓名。浏览器对未分栏的学术输入调用现有模型拆分，字段须可映射到输入原文。明确分栏沿用原流程，常见空格写法在模型暂时不可用时仍可解析。 | [`chainlit_app.py`](../mca_harness/chainlit_app.py)、[`chainlit_conversation_input.py`](../mca_harness/chainlit_conversation_input.py)、[`test_chainlit_conversation_input.py`](../tests/test_chainlit_conversation_input.py) |
| 5. 缺发布日期的官方资料 | 校方正文可支撑与本人明确对应的一般身份、方向和团队披露。未标日期的官网资料按其可支持的口径保留，时间敏感事实仍需查对应日期，背景信息沿用背景评分口径。发布阶段继续逐条核对冻结正文和引文。 | [`academic_originals.py`](../mca_harness/evidence/academic_originals.py)、[`verifier.py`](../mca_harness/evidence/verifier.py)、[`publish.py`](../mca_harness/reporting/publish.py)、[`test_academic_originals.py`](../tests/test_academic_originals.py) |
| 6. 网页正文到下一轮动作 | 原件正文进入模型阅读。模型提取实验平台、项目、设备、方法或官网链接，宿主核对逐字引文，将可用线索交给后续规划，并可在原预算内回读同校官网的原文入口。实际实验分工与采购归属单独核实。 | [`react.py`](../mca_harness/runtime/react.py)、[`context_budget.py`](../mca_harness/runtime/context_budget.py)、[`runner.py`](../mca_harness/runtime/runner.py)、[`test_agentic.py`](../tests/test_agentic.py) |
| 7. 评估与报告 | 已有姓名和单位时把检索重点放在样品、实验执行者、平台和项目责任。报告区分官网背景、当前预算和采购窗口。缺正式经费原件时写清本轮核验缺口。 | [`academic.py`](../mca_harness/decision/academic.py)、[`gap.py`](../mca_harness/evidence/gap.py)、[`narrative.py`](../mca_harness/reporting/narrative.py)、[`test_report_narrative.py`](../tests/test_report_narrative.py) |
| 8. 同一版本的 Chainlit 支持改动 | 当前工作树同时包含通用问答、自然追问、历史对象定位、冻结证据引用、阅读和核验进度展示，以及报告发布失败时的阶段提示。网页入口引用了新模块，候选提交将这些依赖和对应测试一起纳入审批。 | [`chainlit_followup.py`](../mca_harness/chainlit_followup.py)、[`chainlit_conversation_evidence.py`](../mca_harness/chainlit_conversation_evidence.py)、[`chainlit_conversation_index.py`](../mca_harness/chainlit_conversation_index.py)、[`chainlit_history_store.py`](../mca_harness/chainlit_history_store.py)、[`chainlit_progress.py`](../mca_harness/chainlit_progress.py) |
| 9. 综合复核与决策依据 | 在模型预算内一次归并同一机会的已存原件，补看单文档阅读可能遗漏的事实，沿证据或线索选择可执行补查。补查理由、复核结果与关联引文入账，正式结论沿用核验流程。提交清单包含事件注册、审计读取、决策回归及摘要证据只作背景的验收。 | [`evidence_decision.py`](../mca_harness/runtime/evidence_decision.py)、[`runner.py`](../mca_harness/runtime/runner.py)、[`events.py`](../mca_harness/events.py)、[`store.py`](../mca_harness/store.py)、[`test_evidence_decision.py`](../tests/test_evidence_decision.py)、[`test_acceptance.py`](../tests/test_acceptance.py) |

### 22.1 验证与边界

- 同一学者和同一规则完整完成了一次线上复测。它证明 Q05 能发现官方团队页。随后一次修正复测已将团队页作为正文回读并发出了机构采购查询，批次在冻结前中断。该复测未形成对当前经费、建设或采购窗口的完整结论。
- 对另一位学者调用实际模型拆分输入。只读回放旧批次的两份官方网页，七条原先因缺日期被拒的记录通过原件追溯检查。模型提取的学校平台官网链接完成了一次真实回读，具体实验执行人和项目归属仍待核实。
- Chainlit 历史记录问题只做了只读诊断。确认会话库与研究批次分别保存，相关历史和附件未做清理。
- 本机全量测试运行 1122 项，1111 项通过，3 项跳过。其余 8 项在干净的 Git 基线也复现，包括 4 项缺演示归档和 4 项名单数量断言。变更相关的 229 项定向测试通过。
- 发布范围以提交审批报告的文件清单为准。原始批次、本机聊天 SQLite、名单和凭据留在本地。

## 23. 2026-12-07 七维 Q 卡核验雷达图

- 简洁版和详细版在标题下展示同一口径的七维雷达图。每个轴按本机会有已核支持事实的不同 Q 卡计数，
  并标注已核支持卡数和本轨登记卡数。计数从冻结的任务、观察和可追溯原件复算，沿用现有评分与分档规则。
- PNG 随 Markdown 发布。只发布简洁版时一并提交图件。Chainlit 将图片保存为会话私有附件，供正文预览、历史恢复和下载使用。
- 离线回归通过 122 项，包含跨维卡去重、反证和背景隔离、PNG 发布、简洁版回退、历史恢复和附件授权。
- 历史回放复用了林媛的冻结账本和离线报告替身。方向轴复算为 Q01、Q02 共两张，其余轴为零。
- 本地浏览器联调使用隔离的历史库。桌面简洁版和详细版均加载 PNG，移动端详细版随正文缩放。
- 本轮验证范围为相关回归、历史回放和本地浏览器显示。全量套件及新的在线评估留待后续验证。

## 24. 2026-12-07 GitHub 发布范围与离线复验

- 公开仓库候选包含源码、配置、测试和项目文档。名单、临时账本、产品原始手册及带私有链接的设计草稿保存在本地。
- 补齐读取上下文中可选段落字段的兼容处理，并分别验证限额检索和全卡覆盖的重试顺序。
- 归档相关回归使用公开夹具在临时目录重建测试批次。名单导入检查仍需本地提供相应工作簿。
- 在隔离检出中运行 `doctor` 和分组离线回归。配置检查通过，1,191 项测试中 1,184 项通过、7 项跳过。


## 25. 2026-12-08 学术仪器取证与采购窗口补查

- 论文方法段按实际句子识别跨行的仪器名，保留原句、正文行号与论文标识。匹配同一学校及姓名的主页标题后，可用官网范围补查。Q04 优先派发一次方法到平台的查询，Q14 可在现有请求和卡额度内按论文技术补查公开标包。
- 具名项目的采购追查优先于论文里出现的同类设备。窗口仍需核对应标包的采购人、使用或执行方、公告阶段和时间。超出 `time_windows.procurement_priority_months` 且原件无目标方角色的校级公告停止追加 Q15 调用，原件和历史事实留在账本。
- 历史回放复用两次 Chainlit 实测原件和配置快照。谢毅新增 Q14 定向采购查询和 Q04 平台查询。Q14 在原有冻结候选中为零命中，Q04 验证到任务许可。陆延青 2024 年旧标包的两次追加查询不再入队。两者覆盖率仍为 20%，采购窗口仍待核。没有新增外部请求、模型调用或入账事实。
- 离线全量回归运行 1,229 项，1,222 通过，7 项跳过。此变更的线上新增召回、证据入账和覆盖率增益待实测。


## 26. 2026-12-08 学术需求线索与团队级取证

- 批量实验、人工处理负担和程序化操作进入论文及官网的阅读和复核重点。Q02、Q03 登记现有痛点和自动化弱档判断键。与对象有关的论文可以支撑研究环节的弱档。归属已核团队的实物流程按团队记录，实际操作者和设备产权仍分别核对。
- 已归属摘要实际报告批次时，可按较低方向档提交。同行原文的需求线索经引文回查后进入相应 Q 卡补查和详细报告；校级共享平台和未归属标包单独保留。采购定向搜索使用单位和仪器技术词，标包归属可由正式记录中的已核课题组承接。
- 用谢毅和陆延青冻结账本中的旧候选重新走原文核验、七维评分和分档。谢毅的一条程序化表征证据以自动化 1 档入账，覆盖率从 20% 增至 30%；陆延青仍为 20%。两人的窗口均为未知、分档均为待验证。未新增外部请求或模型调用。
- 回归分别检查了摘要批次降档、纯模拟和外部论文不入账、具名团队人工负担可入账、采购公告可凭具名团队归属，以及带原文的弱线索可以派发且不冒充已核事实。
- 离线全量回归运行 1,233 项，1,226 通过、7 项跳过。兼容缺少课题组字段的旧阅读上下文。最后一次候选措辞收窄后，124 项相关回归通过。

## 27. 2026-12-08 按 Q 卡挖掘已读原件中的软条件

- 综合复核按尚待核的方向、痛点、自动化和集成缺口，选择一张适用 Q 卡及少量已读原件。用原文、低档判断键和过往核验原因引导模型，按内容指纹和已复核维度去重。此路径沿用 `saved_evidence_reviews_max` 和单机会模型预算，且保留一次普通综合复核机会。配置入口为 `budgets.focus_saved_q_reviews`。
- 核验区分实物或数据处理步骤、科研结果、操作负担和归属。设备能力、通用预约说明、纯模拟和外协地点保留适用范围。已归属的研究有实际程序控制或实测数据处理时可提交自动化弱档。已有待核候选重新通过后沿用证据编号，事件保存原核验原因。模型复核支持的 Q 卡与真实来源实查数分别记录。
- 同一技术的续研线索须附原文和待核字段。相关缺口仍开放时，可将论文线索送入登记论文索引，限定作者、机构和后续发表日期。项目线索使用既有项目入口。源码核对及历史回放验证了陆延青的便携光谱线索可生成 Q02 的 OpenAlex 补查计划。
- 智谱 `glm-5.3-flash` 在三份冻结原件上进行配对回放。每组最多两次复核、六次额外模型调用，来源请求为零。谢毅在新版核得程序升温脱附，原证据入自动化 1 档，覆盖率从 20% 到 30%。陆延青、单智伟在配对结果中均为 20%，单智伟新版有一次模型调用超时。三份样本的评分规则、分档和采购窗口沿用原口径，实查 Q 卡数分别为 21、22、10。
- 分别用相同冻结原件补验方向档位提示和模型超时。陆延青、单智伟仍为 20%。陆延青历史账本中的 Q02 已超过当前卡片补查上限。本次核实了续研计划的作者、机构、日期和引文，后续论文召回及产业真实样本的覆盖率增益待测。
- 离线全量回归运行 1,238 项，1,231 项通过，7 项跳过。产业模拟验证以同一复核机制调用产业 Q 卡，核实质控数据交接的自动化弱档。变更文件的 Ruff 静态检查、项目编译检查和 `git diff --check` 通过。

## 28. 2026-12-08 工序引文组合与原文补查名额

- 智谱先提取同一原件中相连的实验步骤。宿主将实际送入模型、分别可定位的引文组转成候选。首读未成组时可针对一份已归属原件补读。只落入其他维度的组合可以作为当前缺维的低档候选，须经过智谱确认支持该档位和正式原文核验。配置入口为 `budgets.structured_workflow_review`。
- 在当轮普通补查前，给通过原文验证的非重复线索留一个名额，用于论文续查或角色核验。保护适用 Q 卡首查，至少还需两个来源请求的余量。此前用完普通尝试次数的卡也可使用该名额。任务按机会保存，并沿用原有权限、请求上限和续跑机制。配置入口为 `budgets.review_followup_slots`。
- 根据同一具名执行单元的团队材料和行动原件，形成正式任命、具名分工与实际职责的补查。两处引文在派发前重新核对。角色关联在正式核验前保留为待核信息。对照期间也修复了设备清单误进痛点弱档的问题，预约与操作规则仍按其原文核验。
- 冻结回放用同一份原件、历史请求上限与评分规则调用智谱 GLM-5.3-Flash。陆延青的旧版为 20%，新版通过两处原句核实了实测光强采集及后续重建处理，自动化 1 档入账、覆盖率为 30%。旧版、新版分别调用模型各 3 次。单智伟两组各调用 4 次，覆盖率均为 20%。新版生成带两份原件定位的团队职责补查，并在外部检索前拦截。两人实查 Q 卡数、采购窗口和分档沿用原口径。四组来源请求均为 0。
- 离线全量回归运行 1,242 项，1,235 项通过，7 项跳过。回归覆盖跨段工序、跨文档引文误归、候选低档的语义核验、来源额度不足、同轮普通任务存在时使用名额，以及设备清单误计拦截。Ruff 静态检查、编译和 `git diff --check` 通过。真实来源召回及单智伟的具名职责原件待核。
