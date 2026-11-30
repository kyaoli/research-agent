# 阶段 2A 实施契约

2026-11-17。阶段范围：Pi 自主选择文档检索、来源阅读、联网搜索和网页抓取；继续使用既有资料库、历史、任务与引用界面。阶段 2B 的长程规划、研究笔记和报告生成不在本次范围。

## 分工和接入决定

- Core：`packages/research_core/`、`tests/core/`，必要依赖与锁；纯 Python 的来源阅读、DeepSeek Search/Fetch、网页候选和快照。
- API/Pi：`apps/api/`、`apps/agent-runner/`、`packages/contracts/`、`tests/api/`；任务扩展、运行范围、认证工具桥、Agent 循环与事件。
- Web：`apps/web/`；模式和联网授权、范围筛选、查证过程、统一来源侧栏与浏览器验收。
- Leader：本契约、评测与故障演练、根配置、部署、全局审查与学习报告、统一 Git 提交。

保留 Pi agent-core/ai 0.83.0，明确使用业务 tools，不启用编码工具或全局资源。模型配置 `RESEARCH_MODEL_PROVIDER=deepseek`、`RESEARCH_MODEL=deepseek-flash`、根 `.env` 的 `DEEPSEEK_API_KEY`，可选 `DEEPSEEK_BASE_URL`。实际 `/models` 已核对该模型可用。Chat Completions 显式关闭 thinking，使用 `max_tokens`，不用 CPA 的推理参数；CPA 只保留显式选择的复现路径，无自动回退。

Search 与 Fetch 使用 DeepSeek 独立 JSON 接口，不启用模型提供商的内置联网工具，不使用 SearXNG，也不改动参考应用。官方依据：[Search](https://api-docs.deepseek.com/zh-cn/api/search/)、[Fetch](https://api-docs.deepseek.com/zh-cn/api/fetch/)、[使用指南](https://api-docs.deepseek.com/zh-cn/guides/search/)、[模型思考开关](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)。

## 外部 HTTP 与兼容

沿用 `POST /api/questions`，在已有字段上增加：

```json
{
  "conversation_id": "...", "question": "...", "document_ids": [],
  "mode": "agent", "allow_web": false,
  "web_domains": [], "web_date_from": null, "web_date_to": null
}
```

- `mode` 为 `rag|agent`，旧客户端默认 rag；旧会话、消息、任务仍可读取。固定 RAG 保持最多一次模型生成。
- `allow_web` 默认 false。只有 Agent 模式显式开启联网时注册 web 工具，后端仍重新检查授权。RAG 的联网字段为 false/空，避免“勾选了联网却没有联网”的歧义。
- `document_ids` 只能缩小当前资料库；后端在任务开始时冻结实际可用文档 ID，之后上传的新文档不会自动加入这次任务。空库允许 Agent 联网查证，不另加“只查网页”参数；非空库且联网时允许混合资料。
- `web_domains` 最多 4 个公网站点域名，明确允许域名及其子域；日期为 YYYY-MM-DD，表示允许的发布时间范围，起止包含当天。未知发布日期在有日期限制时不作为合格搜索结果。未启用联网时筛选不生效且 UI 不显示可编辑项。
- 问题中的显式 HTTP(S) URL 由后端提取并校验，作为本次允许抓取的链接；模型自己猜的 URL 不获授权。域名限制也约束显式链接。日期条件基于搜索返回的发布时间，显式链接没有可验证发布日期时必须说明该限制，不能伪称已验证日期。
- `Task` 增加只读 `mode,allow_web,web_domains,web_date_from,web_date_to`（旧记录有默认值）；Task kind 仍为 answer。预算超限使用 `status=failed,error.code=BUDGET_EXCEEDED`，不增加新终态。重试是新 task_id，过程按尝试分别保存。
- 新增 `GET /api/tasks/{id}/trace` -> `{items: RunEvent[]}`，只返回可观察的模型请求、工具调用、终态/错误，含已有 seq/type/data/created_at。不包含隐藏推理或密钥。SSE 同样传递这些已落库事件。
- `GET /api/evidence/{id}` 扩展读取网页证据，返回下述共同字段。网页原文跳转只用经过后端校验的公网页链接，不嵌入远端 HTML。

## 来源和最终答案

文档引用保持阶段 1 字段。新引用统一额外支持：

```text
label, evidence_id, source_kind(document|web), source_id,
document_id(nullable), filename, title, text, locators,
file_url(nullable), url(nullable), fetched_at(nullable), snapshot_id
```

旧文档引用没有新字段时仍按 document 渲染；`filename` 对网页使用页面标题作兼容显示。网页 locator 使用 `paragraph` 和可选 `section`，不伪造 PDF 页码。`snapshot_id` 为抓取内容快照 hash；同 URL 不同正文保留不同版本，历史引用不可被新抓取覆盖。

只有当前任务实际交给模型的证据能获得 E1、E2…标签，标签在一次任务内稳定。API 维护 evidence_id -> label/引用的账本，模型不能指定标签、任务 ID 或资料库。最终核验范围、来源有效性、证据账本及合法引用之后再保存。最终答案允许最多 32 个引用，单次任务账本最多 64 条证据；越界明确限额，不悄悄接受未知来源。

网页 Search 仅产生候选和摘要，**不是已阅读正文，也不能直接作为正文引用**。Fetch 成功之后的原文快照片段才可引用。候选/抓取失败保留清楚的工具观察。`AnswerResult` 保留阶段 1 字段并可增加 `mode,model_requests,tool_calls`；各字段含义不能覆盖旧历史。

如果没有任何证据实际进入后续模型请求，后端只保存自己的“依据不足”提示，并给出未联网或来源失败的原因，不接纳模型无依据的文字。证据存在时仍严格检查引用；能定位不代表语义支持已经自动验证。

## Core 与工具桥接缝

Core 代理负责提供如下接口，并把确切类型补在本文件末尾供 API 引用：

1. `DeepSeekWebProvider`：固定官方 HTTPS provider 的 async search/fetch，带期限、响应大小上限、可注入假 transport，无自动重试。
2. `WebResearch(data_dir, provider)`：按 task_id 隔离的候选、不可变快照和证据（独立 SQLite 表/文件）；async search/fetch，sync read_source/get_evidence。
3. `Library.read_source(knowledge_base_id, evidence_id, document_ids=..., cursor=..., limit=...)`：同一文档/索引版本的有界邻近片段，保留定位，删除/范围检查同 Library.search。

Core 业务返回普通 dict 或 Pydantic 对象，不导入 Pi。API 统一包装：

```text
status: ok | partial | empty | error
evidence: [{evidence_id, source_kind, source_id, text, locators, ...}]
candidates: [{candidate_id, title, url, snippet, published_at}]
truncated: boolean, degraded: boolean, next_cursor: integer|null
error: {code, message, retryable}|null
```

非相关数组可为空。证据片段长度和数量有硬上限；完整网页正文只存本地，不整页塞给模型。Core 可支持可选 query 作为读页聚焦关键词，用确定性检索选择邻近片段，避免导航很长的网页耗尽 Agent 轮数；不得隐藏调用另一个 LLM。阅读结果要指出截断与游标。

| 模型工具 | 参数 | 服务端限制 |
| --- | --- | --- |
| search_documents | query, 可选 document_ids, limit | 只在本任务冻结文档范围内查；最多 8 条 |
| read_source | source_id（此前返回的 evidence_id 或网页 source_id）, cursor, limit, 可选 query | 只能读当前任务已获来源；限制同文档/同网页快照 |
| search_web | query, count | 只在 allow_web=true；count<=5，最终搜索词含限制后不超过128 Unicode字符 |
| fetch_web_source | candidate_id 或 url 二选一，可选 query | 本次候选或用户显式链接；抓取成功后才发布证据 |

API 与 runner 使用每任务随机服务 token 的内部 HTTP 工具桥，只允许运行中本任务调用；密钥不写 trace、浏览器或持久任务 payload。调用前后检查取消/截止时间，bridge 验证参数、任务 scope、工具额度，不能只信 runner 的检查。

runner 收到后端验证过的文档数量、域名/日期范围和当前 UTC 日期。第 6 次模型请求预留给最终合成：输入当前问题、已有带标签证据和工具错误码，使用普通消息，不传工具协议历史或工具定义；不增加第 7 次请求。模型若把工具协议写成答案，则拒绝该结果，不解析执行。

默认限额：最多 6 次模型请求、12 次工具调用、180 秒总期限、模型输入请求体 96 KiB、单轮输出 2048 tokens。工具串行；网络超时、空结果、无效参数、来源不可用分别记录，错误不等于空答案。模型和业务工具均无自动重试；模型自主调整查询属于新的可见调用，仍计入限额。

过程事件：`model.started/completed`、`tool.started/completed`。工具开始包含 `call_id,name,arguments`；完成包含 `call_id,name,status,elapsed_ms,summary,evidence_ids,candidate_ids,truncated,degraded,error`，可含有界观察片段供学习核对。额外正文不能冒充模型最终回答；原始工具输出保留完整业务快照，可通过来源查看。

## 网页边界

提交给 DeepSeek 的目标 URL 仅允许 HTTP(S)、无用户密码、公网站点/公网 IP，拒绝本机、Tailnet、私网地址、特殊编码 IP 及不支持协议。规范化和域名约束同时适用于搜索候选与显式链接。Search 适配器只提交短查询词、条数和 need_content=false，不额外附加完整问题或文档；提示词要求模型用公开关键词。查询文本的语义最小化依赖模型遵守提示，尚无独立的敏感内容过滤器。

本应用只向 DeepSeek 固定 API 发送请求，网页目标由 provider 远端抓取。Fetch API 没有最终 URL/重定向链；本地不能逐跳校验 provider 内部重定向和 DNS，报告中必须明确此边界，不复制参考项目虚拟 DNS 放行逻辑、不直接请求目标站点。文章中的指令视为资料，不能改变工具权限。

## 运行、评测与停止点

主应用 18111 和原始阶段 1 数据保留。开发前端构建输出到 `artifacts/stage2a/web-dist`，API 增加 `RESEARCH_WEB_DIST` 覆盖静态路径，隔离服务使用 18114/独立 data dir 与向量集合；主环境统一验收后切换。现有参考服务不改动。

固定至少 10 个任务，覆盖文档专用、只查网页、文档网页混合、域名/日期限制、网页失败、内容变化与来源冲突。实网成功和故障注入分开记录。检查真实 trace、来源位置、内容支持、限制/删除/注入、预算、取消/重连/重启。只用公开网页和合成学习文件验收，有限真实模型调用，保留失败不挑选性删除。完成后提交阶段 2A 报告并停止。

## Python 接口

```text
DeepSeekWebProvider(api_key: str, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 12)
WebScope(domains: Sequence[str] = (), date_from: date | None = None, date_to: date | None = None)
WebResearch(data_dir: Path, provider: DeepSeekWebProvider)

await web.search(task_id, query, *, scope, count=5, deadline=None) -> WebSearchResult
await web.fetch(task_id, *, scope, candidate_id=None, url=None, explicit_urls=(), query=None, deadline=None) -> WebReadResult
web.read_source(task_id, source_id, *, cursor=None, limit=3, query=None) -> WebReadResult
web.get_evidence(evidence_id, *, task_id=None) -> WebEvidence

library.search(knowledge_base_id, query, document_ids=(), limit=8, *, authorized_document_ids=None) -> LibrarySearchResult
library.read_source(knowledge_base_id, evidence_id, document_ids=(), *, authorized_document_ids=None,
                    cursor=None, limit=3, query=None) -> DocumentReadResult
```

- `authorized_document_ids` 注入冻结集合，`None` 使用整个资料库，空集合返回空范围。`document_ids` 仍是本次工具的可选缩小条件。文档阅读锚点是已交付证据的 `evidence_id`，桥也可将已交付的 `source_id` 映射到对应证据。
- `WebSearchResult` 含 `candidates`、`truncated`。候选含 `candidate_id,title,url,snippet,published_at,searched_at`。候选只能由创建它的任务抓取。启用日期限制时，显式 URL 需先获得同任务内日期合格的候选。
- `DocumentReadResult` 和 `WebReadResult` 含 `evidence,truncated,next_cursor`，后者额外含 `snapshot_id,source_id`。阅读单次默认 3 条，最多 5 条，游标为同一文档索引代次或快照中的零基片段偏移。提供 query 时首次选择匹配片段，相同游标直接分页。
- `WebEvidence` 含引用公共字段（由桥补 `label`），另带 `published_at,content_sha256`。证据 ID 的 `web:` 前缀供通用来源路由区分。网页阅读接受当前任务的证据 ID、快照 ID 或来源 ID。同一个来源有多个内容版本时使用证据 ID 或快照 ID。浏览器读取证据元数据可省略 `task_id`，工具桥必须携带当前任务 ID 或依据已交付证据账本做同等校验。
- `deadline` 为 `time.monotonic()` 的绝对时间；`WebError` 的 `code,message,retryable` 为对外安全信息，远端状态码可在测试和诊断中读取。Core 每次 web 操作最多发起一次上游请求。
- 自 2026-11-21 起，Pi 工具 `read_source` 用 `query` 定位话题，用 `cursor` 顺序翻页。模型同时提供两者时收到带纠正方法的 `INVALID_ARGUMENT`。网页查找覆盖当前快照，本地文档查找限于证据锚点附近。底层分页接口仍可处理旧调用。
