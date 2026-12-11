# 真实 MCP server 冒烟记录

- 时间：2026-12-11（本机 Windows 11，Node v24.15.0 / npm 11.7.0）
- server：`npx -y @modelcontextprotocol/server-everything`（官方参考实现，stdio 传输）
- 客户端：本项目 `StdioMCPClient` + `MCPToolAdapter`（`scripts/mcp_smoke.py`）
- 结果：`tools/list` 返回 16 个工具，名称映射为 `mcp__everything__<tool>`；
  `echo` 调用返回 `[{"type":"text","text":"Echo: MCP 真实 server 冒烟"}]`。

```
发现工具 16 个：
  - mcp__everything__echo
  - mcp__everything__get-annotated-message
  - mcp__everything__get-env
  - mcp__everything__get-header-params
  - mcp__everything__get-resource-links
  - mcp__everything__get-resource-reference
  - mcp__everything__get-structured-content
  - mcp__everything__get-sum
  - mcp__everything__get-tiny-image
  - mcp__everything__gzip-file-as-resource
  - mcp__everything__trigger-list-changed
  - mcp__everything__trigger-log-messages
echo 结果： [{"type": "text", "text": "Echo: MCP 真实 server 冒烟"}]
```

复现：

```powershell
.venv\Scripts\python.exe -X utf8 scripts\mcp_smoke.py
```

边界：只验证了官方参考 server 的 stdio 路径；企业内网 MCP server 的鉴权、
SSE/HTTP 传输与分页仍未在真实服务上验证（HTTP 客户端只有单测）。
