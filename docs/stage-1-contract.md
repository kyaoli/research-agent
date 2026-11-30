# 阶段 1 实施接口约定

2026-11-16。供并行实施与集成核对；对用户的学习解释在阶段报告中补充。

## 分工与范围

- Core：`packages/research_core/`、`pyproject.toml`、`uv.lock`、`tests/core/`、`tests/fixtures/stage1/`、`scripts/eval_retrieval.py`。持久资料、Docling/TXT/Markdown 解析、FTS5+Qdrant、来源与索引代次。
- Backend：`apps/api/`、`apps/agent-runner/`、`tests/api/`、`packages/contracts/`。API、任务/对话持久化、入库子进程、固定 RAG 无工具生成、取消、引用校验、事件流。
- Frontend：`apps/web/`。React 界面、构建、浏览器交互验证。
- Leader：接口协调、运行部署、端到端评测、独立审查、学习报告和 Git 提交。

只实施阶段 1，不加入自主联网研究。默认单用户 Tailnet 应用，浏览器不接触模型或 Qdrant 密钥。应用 API 与页面同源；写入请求拒绝跨站 Origin。无组织账号或多用户权限承诺。

## HTTP 约定

所有列表返回 `{items: [...]}`；错误返回 `{error: {code, message}}`。时间为 ISO 8601。UI 不直接展示异常堆栈。

| 方法与路径 | 输入 | 输出 |
| --- | --- | --- |
| GET /api/knowledge-bases | 无 | items: KnowledgeBase |
| POST /api/knowledge-bases | `{name}` | KnowledgeBase |
| GET /api/documents | `knowledge_base_id` | items: Document |
| POST /api/documents | multipart `knowledge_base_id`, `file` | `{document, task_id, duplicate}` |
| DELETE /api/documents/{id} | 无 | `{status:"deleted"}` |
| POST /api/documents/{id}/reindex | 无 | `{document, task_id}` |
| GET /api/documents/{id}/file | 无 | 原始文件，PDF inline |
| POST /api/conversations | `{knowledge_base_id}` | Conversation |
| GET /api/conversations | `knowledge_base_id` | items: Conversation |
| GET /api/conversations/{id} | 无 | Conversation 加 `messages` |
| POST /api/questions | `{conversation_id, question, document_ids:[]}` | `{task_id, conversation_id}` |
| GET /api/tasks | 可选 `knowledge_base_id` | items: Task |
| GET /api/tasks/{id} | 无 | Task |
| POST /api/tasks/{id}/cancel | 无 | Task |
| POST /api/tasks/{id}/retry | 无 | 新 Task |
| GET /api/tasks/{id}/events | `after` 或 Last-Event-ID | SSE，id 为序号，data 为 RunEvent |
| GET /api/evidence/{id} | 无 | Evidence 加 `filename`, `file_url` |

KnowledgeBase：`id,name,created_at`。

Document：`id,knowledge_base_id,filename,format,status,created_at,error,chunk_count`。status 为 queued/processing/ready/failed/cancelled/interrupted/deleted；error 可空，不能带私密堆栈。文件按哈希去重，同资料库重复上传返回已有文档；失败/取消资料允许重新入库。

Conversation：`id,knowledge_base_id,title,created_at`。Message：`id,role,content,created_at,task_id,citations:[],status`。Message 的 completed 表示该条文本已提交，不代表关联任务成功；只有通过引用校验的回答才能作为最终 assistant 消息。流式草稿保留在任务事件中。

Task：`id,knowledge_base_id,kind,status,stage,created_at,error,result,document_id,conversation_id,retry_of`。kind 为 ingest/answer；status 为 queued/running/succeeded/failed/cancelled/interrupted；结果、关联 ID 和前次任务 retry_of 可空。重试保留前次任务，重复提交同一任务的重试不重复创建后继。

POST /api/questions 支持可选 Idempotency-Key，同一会话相同 key 不重复生成；没有 key 时只合并同会话中相同且仍待处理的问题，已完成问题允许用户明确再问。

AnswerResult：`answer,citations,refused,degraded,timings,usage`。Citation：`label,evidence_id,document_id,filename,text,locators,file_url`。label 为 E1、E2；正文使用 `[E1]`，前端显示可点击来源，不暴露长哈希。来源和正文不得作为 HTML 直接插入。

RunEvent：`seq,task_id,type,data,created_at`。常用 type 为 progress/text.delta/completed/failed/cancelled/interrupted。SSE 以普通 message 推送 JSON（不依赖自定义 event 字段），支持序号重连。事件落库后再发送。Task 查询和对话历史是最终结果的事实来源。

## 执行约定

上传支持 PDF/DOCX/TXT/MD，初始上限 20 MiB。路径由后端生成，客户端文件名只作展示。文档范围只允许缩小当前会话资料库，空数组代表当前库所有 ready 文档，跨库 ID 返回拒绝。

入库独立子进程、并发 1；取消终止对应子进程且不发布未完成索引。重启时将未完成任务标为 interrupted；本阶段不承诺精确断点续跑。索引新代次成功后才可查询；删除立即阻止检索，异步/可重试清理向量，不把删除文件伪装成仍可打开。

固定 RAG：检索 → 限长证据 → Pi 无工具单轮生成 → 引用存在/范围校验 → 保存答案。正常一次生成；无证据可直接拒答。相同主题但无答案时由模型明确说明缺少依据。旧回答不用作事实来源，不默认为多轮指代问答。任何新模型调用都记账，前端草稿与完成答案分开。

Core Python 公开接口由 Core 代理尽早与 Backend 确定并追加到本文件或单独说明。SQLite 业务状态为权威，FTS5 与 Qdrant 候选都必须校验有效文档/代次。向量库失败可退回词法检索，并在结果中标明 degraded。

## 运行与验收

应用拟绑定当前 Tailnet IPv4 的 18111，Qdrant 绑定 18112；实施前确认占用。Qdrant 服务凭证与全部配置由根 `.env` 加载。Leader 启动独立 Qdrant 与应用，现有参考服务保持独立。

至少 12 份合成文档、30 个预先定义的问题，包含英文、表格、扫描件、跨文档、无答案和跨库。先固定问题与证据标注再运行检索和答案评测；如调参须披露开发集口径，不能宣称泛化能力。端到端验收另外覆盖上传、重复、删除、重试、取消、刷新/重启恢复、引用打开和向量故障降级。
