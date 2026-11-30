# 用 MCP 客户端检索资料与补读原文

`apps.mcp` 是独立的 CPU 进程。官方 Python MCP SDK 处理协议协商、发现和传输，两种传输调用同一个 `ResearchService`。`Library` 负责文档目录、混合检索和原文定位，`WebResearch` 负责搜索候选和正文快照。进程直接使用工作台的数据目录与检索配置，无需启动 FastAPI、LangGraph、Pi 或聊天模型。[业务封装](../apps/mcp/service.py) · [传输入口](../apps/mcp/server.py)

## 配置访问范围

在仓库根目录执行 `uv sync --locked`。先使用目标账号登录工作台，在浏览器的同源会话中打开 `/api/auth/me` 获取用户 ID，再从 `/api/knowledge-bases` 和 `/api/documents?knowledge_base_id=<库ID>` 获取可读资源的 ID。

每个 MCP 实例固定服务一个用户。启动进程的运维人员在根目录 `.env` 指定用户 ID 及可访问的库和文档。HTTP Bearer 绑定这个实例的用户，stdio 使用启动时的用户配置。给另一用户提供服务时使用独立配置、令牌及端口。HTTP 令牌独立于工作台登录会话，停用 MCP 凭证需要轮换实例令牌并重启服务。

```dotenv
RESEARCH_MCP_OWNER_ID=<目标账号的用户ID>
RESEARCH_MCP_SCOPE='{"kb-1":["document-a","document-b"],"kb-2":"*"}'
RESEARCH_MCP_ALLOW_WEB=false
```

启动时逐库检查该用户是否为库所有者，或库是否为公共只读示例；每次工具调用继续校验库的可见性。缺少用户 ID、授权他人私有库、未知库、跨库文档和重复的资料库键都会阻止启动。库 ID 对应的值为 `"*"` 时，授权该库在启动时已有的文档。值为 `[]` 时，只展示库名。默认配置 `{}` 表示零个资料库。新增文档在下次启动时按配置重新核准。删除的文档即时失去可读性，重建索引后以当前有效的证据 ID 为准。修改授权或轮换令牌后重启 MCP 进程即可。

旧工作台目录中若仍有 `application.sqlite`，需先执行一次性迁移，并将 `RESEARCH_DATA_DIR` 指向新的目标，MCP 会在打开检索元数据前检查这一点。

数据路径、Qdrant 地址与凭据、Embedding 和可选 CPU 重排参数沿用 `Library.from_env`。核心初始化 SQLite 时需要数据目录的写权限。环境变量优先于根目录的 `.env`。MCP 设置 `HF_HUB_OFFLINE=1`，模型权重需预先准备在本机。模型或向量服务不可用时沿用核心的关键词降级并返回 `degraded=true`。[配置模板](../.env.example)

## 启动与连接

**stdio** 由客户端启动子进程，默认传输为 `stdio`。在仓库根目录可执行 `.venv/bin/python -m apps.mcp --transport stdio`。标准输出传送逐行 JSON-RPC，诊断写到标准错误。支持 `mcpServers` 格式的客户端可以使用以下配置，将两处路径替换为本机仓库绝对路径。

```json
{
  "mcpServers": {
    "research": {
      "command": "/absolute/path/to/research-agent/.venv/bin/python",
      "args": ["-m", "apps.mcp", "--transport", "stdio"],
      "env": {"PYTHONPATH": "/absolute/path/to/research-agent"}
    }
  }
}
```

**Streamable HTTP** 使用独立端口。用 `openssl rand -hex 32` 生成随机令牌，保存在根目录 `.env` 的 `RESEARCH_MCP_TOKEN` 和客户端的凭据配置中。以下命令从仓库根目录启动服务。

```sh
.venv/bin/python -m apps.mcp --transport streamable-http
```

客户端传输类型选择 Streamable HTTP，URL 填 `http://<本机 Tailscale IPv4>:18127/mcp`，请求头填 `Authorization: Bearer <令牌>`。省略 `RESEARCH_MCP_HOST` 会使用 `tailscale ip -4`。显式指定的 Tailnet 地址须与本机相应的 IPv4/IPv6 地址匹配。IPv6 URL 的地址用方括号包裹。显式回环地址可用于本机测试。端口由 `RESEARCH_MCP_PORT` 指定，范围为 1024–65535。

每次 HTTP 请求都校验 Bearer 和精确的 Host，携带 Origin 时还须与服务源一致。客户端通过 `initialize` 取得 `Mcp-Session-Id`，后续请求携带会话 ID 和协商的协议版本。SDK 在同一 `/mcp` 端点处理 POST、GET 的 SSE 流与 DELETE。客户端关闭时可删除会话。服务重启或会话失效后需重新初始化。当前为单进程、单一共享授权，直接通过 Tailnet 传送 HTTP，支持预配置请求头的客户端。没有 OAuth 登录、跨重启会话或断线事件重放。[MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

## 六个工具

工具发现返回严格的输入 JSON Schema。常见阅读流程是先从 `list_knowledge_bases` 取得库 ID，用 `search_documents` 找到带定位的证据，再将该条的 `source_id` 或 `evidence_id` 传给 `read_source` 的 `source_id` 参数。

| 工具 | 主要参数 | 返回内容 |
| --- | --- | --- |
| `list_knowledge_bases` | 可选 `cursor`、`limit` | 可见的 `knowledge_bases`，默认 20 项，每次最多 50 项 |
| `list_documents` | `knowledge_base_id`，可选分页 | 授权的 `documents`，含 ID、文件名、状态和片段数 |
| `search_documents` | `knowledge_base_id`、`query`，可选 `document_ids`、`limit` | 库内排序过的 `evidence`，最多 8 条，可指定最多 20 个 ID 缩小范围 |
| `read_source` | `source_id`，文档还需 `knowledge_base_id`，可选 `cursor`、`limit`、`query` | 从来源开头、证据附近或指定游标补读，每次最多 5 段，使用 `next_cursor` 继续 |
| `search_web` | `query`，可选 `count` | 最多 5 个候选，含 `candidate_id`、URL、摘要与可得的发布日期 |
| `fetch_web_source` | `candidate_id` 或 `url` 二选一，可选 `query` | 保存并返回带 URL、抓取时间、快照 ID、证据 ID 和定位的网页正文 |

文档证据含文档、来源、快照、证据 ID 和 `locators`，定位可包含页码、坐标、章节或段落。文档来源 ID 通过本会话曾返回的证据定位。进程最多缓存 1,024 个来源锚点，失效时重新检索即可。文档证据 ID 也可以直接在冻结范围内解析。网页候选、来源及快照的读取授权随会话结束而失效，持久化记录仍保存在数据目录的 `web.sqlite`。

业务结果在 `structuredContent` 中，同时提供等价的 JSON 文本。`status` 取 `ok`、`empty`、`partial` 或 `error`。检查 `truncated`、`degraded` 和 `next_cursor` 可区分截断、降级与可继续分页。每份结构化结果的紧凑 UTF-8 JSON 上限为 32,000 字节，传输包还包含兼容文本与协议字段。普通错误置 `isError=true`，`error` 含 `code`、固定消息和 `retryable`。常见代码有 `OUT_OF_SCOPE`、`INVALID_ARGUMENT`、`WEB_DISABLED`、`RESPONSE_TOO_LARGE` 和 `RATE_LIMITED`。未知工具使用 JSON-RPC `-32602`。超限补读可缩小 `limit`。

同一检索目录下，绑定到同一工作台用户的 MCP 实例，通过 `RESEARCH_REDIS_URL` 共享一个滚动 60 秒的额度。`RESEARCH_RATE_MCP` 默认 120。HTTP 在验证 Host、Origin 和 Bearer 后，对每次 POST 计数，包括初始化和工具调用。超限返回 HTTP 429，`Retry-After` 是再次尝试前需等待的整秒数。stdio 对已知工具调用计数，超限时在工具结果中返回 `RATE_LIMITED`。Redis 未配置或不可达时，各进程使用各自的内存窗口。每进程同时最多执行一次 CPU 文档检索。HTTP 请求体最多 64 KiB，最多 64 个并存会话，空闲 30 分钟回收。

## 显式授权网页访问

只有设置 `RESEARCH_MCP_ALLOW_WEB=true` 并提供 `DEEPSEEK_API_KEY` 才会构造网页服务。下面的配置仅允许指定域名及子域，按两端均包含的 UTC 发布日期过滤。工具调用方无权放宽配置。

```dotenv
RESEARCH_MCP_ALLOW_WEB=true
RESEARCH_MCP_WEB_DOMAINS='["sqlite.org"]'
RESEARCH_MCP_WEB_DATE_FROM=2024-01-01
RESEARCH_MCP_WEB_DATE_TO=2026-11-24
RESEARCH_MCP_WEB_URLS='["https://sqlite.org/wal.html"]'
```

域名数组最多 4 项，空数组允许搜索任意符合公开 URL 校验的站点。直接提交的 URL 须匹配服务端配置的链接。通常可先搜索，再用同一会话的候选 ID 抓取。设置日期条件时，缺少合格发布日期的直链也会被拒绝。搜索词或抓取目标会发送至 DeepSeek，服务端仅接受无嵌入凭据的公开 HTTP(S) URL。远端 DNS 解析和重定向由供应商处理。搜索摘要用于筛选候选，正文证据来自抓取的快照。[核心网页边界](../packages/research_core/web_research.py)

## 离线复验

```sh
.venv/bin/python -m pytest -q tests/mcp
```

测试使用官方客户端经 stdio 子进程、HTTP 套接字发现并调用工具，构建临时 SQLite 文档库，检查拒绝路径、分页与会话终止。显式联网测试仅替换 DeepSeek 的 HTTP 上游，实际执行日期和域名过滤、快照保存和跨会话拒绝。
