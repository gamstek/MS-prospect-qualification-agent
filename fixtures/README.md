# 测试与演示样例

`fixtures/` 保存 Agent 的演示名单、离线回放数据和 MCP 测试样例。

| 内容 | 用途 |
| --- | --- |
| [`demo_academic.csv`](demo_academic.csv) | 3 名学者的小批名单，用于学术轨离线演示。 |
| [`demo_industry.csv`](demo_industry.csv) | 1 家企业（万华化学）的名单，用于产业轨离线演示。 |
| [`demo_live_academic.csv`](demo_live_academic.csv) | 1 条利物浦大学学者记录，用于 `--live` 在线检索验证。 |
| [`public_events/`](public_events/) | 7 条公开记录样例，供默认离线回放和验收测试使用。事件目录包含 `meta.json`（来源信息）、`text.txt`（固定文本）和 `claims.json`（预先标注的候选事实），部分含 `raw/`（原始响应）。 |
| [`mcp/`](mcp/) | 包含 [`mock_server.py`](mcp/mock_server.py) 和 4 条 [模拟事件](mcp/public_events/)，用于 MCP 握手、工具调用和异常处理测试。 |
