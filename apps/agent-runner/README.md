# Pi 文档研究 Runner

阶段 2A 的工作台通过 `src/agent-cli.ts` 运行 Agent 问答。Pi 自主调用资料检索和来源阅读工具，显式开启联网后可继续搜索候选和抓取正文。后端为任务冻结可查的文档，用单次运行凭证验证每个工具请求，并记录传给模型的原文片段。网页候选摘要帮助选择要抓取的来源，引用标签来自已经取得的原文。

工作台正式配置使用 `RESEARCH_MODEL_PROVIDER=deepseek`、`RESEARCH_MODEL=deepseek-flash`、`DEEPSEEK_API_KEY`。可选 `DEEPSEEK_BASE_URL`，默认 `https://api.deepseek.com`。DeepSeek Chat Completions 明确关闭 thinking，限制单轮输出为 2048 tokens。每个 Agent 任务的上限为 6 次模型请求、12 次工具调用、180 秒和 96 KiB 模型请求体。最后一次可用请求预留给合成，只传原问题及已取得的标签和证据。模型出错后可在任务面板显式重试。

工具和模型事件从 stdout 的 JSON Lines 转为持久任务事件。工作台通过 SSE 看草稿和进度，也可通过任务的 trace 接口查看曾发生的模型和工具调用。每轮只将经过验证的业务观察交给模型，认证信息由子进程经 stdin 接收并用于请求头。

[工具观察](../../packages/contracts/stage2a-tool-observation.schema.json) · [任务事件](../../packages/contracts/stage2a-run-event.schema.json) · [Agent 回答](../../packages/contracts/stage2a-answer-result.schema.json)

## 阶段 2B：多轮研究

`src/agent-cli.ts` 输入加上 `"mode":"research"` 启用研究模式；省略时沿用阶段 2A。研究模式使用同一个 Pi 工具循环，最多 16 次模型请求、24 次工具调用及 600 秒。工具串行执行；一个批次超出剩余额度时，多余调用不会发送给后端。模型可提前完成；触及最后一个模型名额或用尽工具预算时，预留一次无工具综合。取消、超时或模型失败会结束任务，不自动重试。

模型先拟定 2–5 个子问题，再查原文、写笔记，按证据缺口或冲突有重点地补查。`update_research_notes` 单次最多提交六项，以同一 `subquestion` 更新既有笔记；`finding`、`gap`、`conflict` 和 `citations` 可省略以保留字段，清空缺口时提交 `"gap":""`。`read_research_notes` 可按子问题重载。两个工具经同一后端桥执行，`notebook` 包含笔记版本及内容；只有已经交付的原文可被引用。上下文过大时，Runner 以笔记内容和缩短的原文片段代替冗长的工具消息，保留稳定笔记字段、证据 ID 和 `E#` 标签。

模型按 `COMPLETION: complete|partial` 加 Markdown 报告的格式输出，Runner 去掉内部标记，在 `run.completed` 返回 `answer` 与 `completion`。报告含一个标题，以及研究问题与范围、主要发现、逐项分析、冲突与不确定性、结论、引用来源六个二级标题。报告正文和来源表必须使用同一组有效 `[E#]` 标签。后备状态为 `partial`；缺少原文时返回 `INSUFFICIENT_EVIDENCE`，成功拿到原文但模型输出未通过结构或引用检查时返回明确失败。研究草稿不以 `text.delta` 公开；任务事件仍能展示模型和工具进度。

## 固定文档问答

阶段 1 的问答入口是 `src/qa-cli.ts`。应用后端先做好检索和范围校验，通过标准输入把一个问题和有长度限制的证据列表传给它。Pi 在内存里用空工具列表发出一次流式生成请求。模型应使用 `[E1]` 之类的证据标签，无足够依据时返回约定的拒答标记。API 读取模型和正文事件，核对引用后才把回答写入对话历史。

正常使用时从工作台提交问题，FastAPI 负责启动此子进程。进程从项目根目录 `.env` 读取同一套模型配置，进程环境中同名值优先。问题和文档片段由 stdin 传递。该流程一次生成，用户可在任务面板发起新尝试。无检索证据时后端直接拒答，无需启动 Pi。

问题输入、工作台 SSE 事件和最终回答的数据格式见对应契约。[问答输入](../../packages/contracts/stage1-question-input.schema.json) · [任务事件](../../packages/contracts/stage1-run-event.schema.json) · [回答结果](../../packages/contracts/stage1-answer-result.schema.json)

## 阶段 0 演示

阶段 0 的 CLI 通过 OpenAI 兼容 `/chat/completions` 流式接口调用已配置的模型。Pi Agent 根据问题决定是否调用 `search_documents`，通过受令牌保护的业务 HTTP 接口检索，再用返回的证据回答。

### 运行

需要 Node.js 22.19 或更高版本。CLI 从项目根目录的 `.env` 读取模型配置、`RESEARCH_API_URL` 和 `RESEARCH_SERVICE_TOKEN`。相同名称的进程环境变量优先。显式使用 `RESEARCH_MODEL_PROVIDER=cpa` 可用 `CPA_BASE_URL` 和 `CPA_API_KEY` 复现实验。这个入口和固定问答入口也兼容阶段 1 未声明提供商的 CPA 配置。

```sh
npm --prefix apps/agent-runner ci
npm run --silent --prefix apps/agent-runner start -- \
  --query '请比较设备 A 和设备 B 的电池续航，并引用你查到的证据。' \
  --json
```

`--api-url` 可覆盖 API 地址。运行默认限时 120 秒，全程最多四次模型 HTTP 尝试，可用 `--deadline-ms` 和 `--max-attempts` 调整。Ctrl-C 可取消在途的模型请求或检索。省略 `--json` 时输出模型文本增量。

CLI 把模型请求、检索调用和文本增量输出为 JSON Lines。末尾是 `run.completed`、`run.failed` 或 `run.cancelled`。凭据只用于构造 HTTP 认证头，事件包含用户文本、检索参数和答案，建议只在阶段 0 的合成语料上保存完整演示轨迹。`run.completed.evidence_ids` 是本次检索返回过的证据 ID。答案正文的 `[evidence_id]` 表示模型实际引用。

`runResearch(config, options)` 接受 `AbortSignal` 和事件监听函数，返回普通对象。也可以通过 `createSearchDocuments` 直接调用同一检索接口。示例集成脚本可以同时验证合成资料的实际 HTTP 检索和答案引用。 [阶段 0 演示](../../README.md)

### 预算与隔离

- 依赖锁定 `@earendil-works/pi-agent-core` 和 `@earendil-works/pi-ai` 0.83.0。Pi Agent 在内存中运行工具循环，显式注入模型配置及检索工具。CLI 无监听端口，会话、工具和模型配置均由应用组装。
- 模型请求的计数闸门在 HTTP 发出前。每次模型轮至多重试一次可重试的连接或 HTTP 错误，并受总次数、`Retry-After` 和原始期限约束。收到流以后发生的异常及空回复直接报告。Pi Agent Core 本身不执行自动重试或压缩，供应商 SDK 的重试显式关闭。
- 模型元数据的 `contextWindow` 设为 32768，仅是适配层保守配置。HTTP 模型请求另受 24000 字节请求体限制，单次输出上限 2048 token。当前 CPA 元数据未提供模型实际上下文上限。
- 用量来自 Pi 归一化后的流式响应。无法确认的用量写为 `null`。`input_tokens` 表示 Pi 归一化后的非缓存输入量，缓存字段独立记录。

```sh
npm --prefix apps/agent-runner run typecheck
npm --prefix apps/agent-runner test
```

测试向 Pi 的实际 HTTP 适配层注入可取消的合成 SSE 和检索响应，无需服务监听、本地模型或实际凭据。
