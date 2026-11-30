# 参考项目的体验部署记录

发布仓阶段 3 的采集端口、日志关联与容量实测见[多用户架构](multi-user-architecture.md)和[并发压测报告](load-test-report.md)。

发布仓阶段 2 支持独立 API、多车道 Worker 和 Redis。启动与隔离联调见[阶段 2 验收](stage2-workers-redis.md)。

发布仓现版通过 PostgreSQL 持久化业务状态，工作台需要登录。下方单用户地址、SQLite 工作流及评测结果是历史部署记录。本次在独立实例验收，现有运行服务未切换。[新版配置、迁移与验收](postgres-tenancy.md)

记录日期：2026-11-13。此文档记录 `/path/to/research-agent` 中的体验环境；服务状态、地址和模型可用性会变化，维护时应重新检查。凭据只保存在实际配置中，不写入本文。

自研工作台使用 DeepSeek，最近一次更新是 **2026-11-21**。维护与验收见文末的[逐段核对部署记录](#逐段核对与-sqlite-选型演示)，日常访问[资料研究工作台](http://<tailscale-ip>:18111/)。

## 访问与服务

各应用以当前用户的 systemd 用户服务运行，绑定本机 Tailscale IPv4 `<tailscale-ip>`，已启用用户服务自启动，用户 lingering 已开启。Jupyter、GPT Researcher 和 Docling 免登录令牌，Kotaemon 关闭用户管理；其中 Jupyter 可执行当前用户权限的代码。Local Deep Research 使用自身的用户注册和登录及加密数据库。

| 项目 | 访问地址 | 用户服务 | 入口与工作目录 |
| --- | --- | --- | --- |
| Deep Research From Scratch | `http://<tailscale-ip>:18888/lab` | `research-agent-notebook.service` | `runtime/launch-notebook.py`；`runtime/tutorial` |
| GPT Researcher | `http://<tailscale-ip>:18001/` | `research-agent-researcher.service` | `runtime/launch-researcher.py`；`reference/repositories/gpt-researcher` |
| Kotaemon | `http://<tailscale-ip>:18003/` | `research-agent-kotaemon.service` | `runtime/launch-kotaemon.py`；`reference/repositories/kotaemon` |
| Docling | `http://<tailscale-ip>:18002/` | `research-agent-docling.service` | `runtime/docling_web.py`；`runtime` |
| Local Deep Research | `http://<tailscale-ip>:18004/` | `research-agent-local-deep-research.service` | `runtime/launch-local-deep-research.py`；`reference/repositories/local-deep-research` |

各服务单元位于 `~/.config/systemd/user/`。例如，检查或重启 Docling：

```bash
systemctl --user status research-agent-docling.service
journalctl --user -u research-agent-docling.service -n 100 --no-pager
systemctl --user restart research-agent-docling.service
```

修改单元文件后执行 `systemctl --user daemon-reload`。IP 被写入启动脚本或单元文件；若 Tailscale 地址变化，应检查所有监听地址并从另一台 Tailnet 设备验证。`systemctl is-active` 或网页 HTTP 200 只证明服务启动，不证明搜索、模型推理或文档识别成功。

## 共用配置

启动脚本从项目根目录 `.env` 读取 `CPA_BASE_URL` 和 `CPA_API_KEY`，映射为各项目使用的 OpenAI 兼容接口配置。不要在文档、日志或示例中复制密钥。实际默认模型以启动脚本及应用的持久化配置为准；本次部署使用的 CPA 聊天模型包括 `gpt-6-luna` 和 `gpt-6.1-sol`。当前 CPA 接口的 Embedding 测试返回 404，因此 Kotaemon 使用本地 Embedding。

各项目使用独立虚拟环境：Docling 在 `runtime/docling-venv`，其余项目在各自参考仓库的 `.venv`。安装时将依赖和模型下载到本机；更新环境前应检查锁文件、磁盘空间、已有数据和下面的模型路径。

## Deep Research From Scratch

- `runtime/tutorial/` 是为体验制作的 Notebook 和源码副本，参考仓库的原始示例仍在 `reference/repositories/deep_research_from_scratch/`。服务使用原仓库 `.venv`，并通过 `PYTHONPATH` 加载体验副本。
- 体验副本将示例中的模型改为现有 CPA 模型。`runtime/tutorial/search_adapter.py` 用免密钥的 DDGS 搜索替代 Tavily；它只返回搜索摘要，不等同于 Tavily 原来的网页全文结果。搜索后端可能超时，MCP 示例还需要 Node.js/npx 和对应 MCP 服务。
- Jupyter 配置为空令牌、无密码，仅绑定当前 Tailscale 地址。已验证网页可访问及体验副本的模型调用；并未逐个端到端验证全部 Notebook。

## GPT Researcher

- 主程序和报告输出位于 `reference/repositories/gpt-researcher/`；报告和日志分别保存在该目录的 `outputs/` 和 `logs/`。服务通过 `runtime/launch-researcher.py` 启动。
- 默认使用 DDGS 检索，指定 Bing 后端与本机 Mihomo 代理 `127.0.0.1:7890`。免费搜索和部分站点仍可能超时或返回 403。
- 本机 Mihomo 使用 `198.18.0.0/16` 虚拟 DNS 地址。参考仓库的 `gpt_researcher/utils/url_security.py` 增加了通过 DNS-over-HTTPS 校验虚拟地址对应域名的逻辑，配置在启动脚本的 `RESEARCH_FAKE_IP_RANGE`、`RESEARCH_DOH_URL` 和 `RESEARCH_DOH_PROXY` 中；`gpt_researcher/retrievers/duckduckgo/duckduckgo.py` 支持通过环境变量设置搜索后端和代理。真实连接没有固定到 DNS 校验的地址，仍存在原项目所述的 DNS 重解析窗口。
- 这些修改以及 `tests/test_url_security.py` 中的回归测试是参考仓库内的未提交修改。更新或重置该仓库之前应先检查并保留它们，更新后重新验证搜索和网页抓取。
- 2026-11-13 通过网页使用的 WebSocket 发起实际研究，成功抓取网页并生成带引用的 Markdown、PDF、Word 报告；相关安全检查和抓取测试 40 项通过。示例报告：`reference/repositories/gpt-researcher/outputs/task_1794556160_86f7b3ab9e.md`。

## Kotaemon

- 使用参考仓库的 Python 环境启动 Gradio 应用，关闭用户管理以满足免登录体验。`runtime/launch-kotaemon.py` 配置 CPA 聊天模型和本地中文 Embedding `BAAI/bge-small-zh-v1.5`，模型文件在 `runtime/fastembed-cache/fast-bge-small-zh-v1.5/`。
- 上传文件、索引及应用数据库保存在 `reference/repositories/kotaemon/ktem_app_data/`；SQLite 数据库为 `ktem_app_data/user_data/sql.db`。Kotaemon 首次初始化后将模型配置写入数据库，包括接口配置；后续更改 `.env` 不代表数据库中的模型设置会自动更新。维护或迁移时应保护和备份应用数据及其中的凭据。
- 已验证页面访问、CPA 聊天接口调用和本地 Embedding 生成 512 维向量；尚未完成从界面上传文档、建立索引到引用问答的完整验证。

## Docling

- `runtime/docling_web.py` 是本次添加的简易上传界面，调用本机 Docling `DocumentConverter`，将上传文件放在临时目录并返回 Markdown；它不是 Docling 仓库自带的完整 Web 应用。当前环境使用 Docling 2.150.0、RapidOCR 3.10.0 和 CPU 版 PyTorch 2.7.1。
- PDF 解析使用本地版面、表格和 OCR 模型。Docling/Hugging Face 模型缓存位于 `~/.cache/huggingface/hub/`；缺失的 RapidOCR 识别权重已下载并验证 SHA-256，位于 `runtime/docling-venv/lib/python3.12/site-packages/rapidocr/models/PP-OCRv6_rec_small.pth`。重建虚拟环境可能移除该文件，届时需重新准备并验证。
- 已通过网页接口转换一份没有文字层的合成扫描 PDF，识别出中文、英文、日期和编号；测试输入与结果在 `runtime/ocr-verification/`。该测试不能代表模糊、倾斜或复杂排版扫描件的效果。

## Local Deep Research

- 仓库在 `reference/repositories/local-deep-research/`，使用 Python 3.12 独立 `.venv` 和 `uv pip install` 安装源码，前端使用 `npm ci` 和 `npm run build` 生成；当前安装为 2.0.0、CPU 版 PyTorch 2.7.1。运行时入口是 `runtime/launch-local-deep-research.py`。
- 应用数据和用户数据库位于 `runtime/local-deep-research-data/`。SQLCipher 已验证可用；初次访问需自行注册账号，登录密码关系到个人加密数据库，迁移和备份时需同时保留数据与密码。应用通过 `.env` 的 CPA 配置使用 `openai_endpoint` 和 `gpt-6-luna`。
- 搜索依赖独立容器 `research-agent-searxng`，访问地址 `http://<tailscale-ip>:18005/`，使用 Docker `unless-stopped` 重启策略。配置和缓存位于 `runtime/searxng/`；本机代理在 `127.0.0.1:7890`，JSON 输出已开启。应用通过环境变量锁定 SearXNG URL、JSON 格式和搜索工具；公开搜索引擎可能限流或拒绝请求。
- 已验证登录页面、SQLCipher、项目内 CPA 模型调用、SearXNG 搜索以及通过项目程序接口完成一次精简研究摘要；尚未用用户账号在网页上端到端生成报告。通过 HTTP 在 Tailnet 访问，应用提示会话 Cookie 不带 Secure 标记。

## 自研项目阶段 0 验证环境

记录日期：2026-11-14。此项是新应用的接入实验，与上述参考项目独立；没有新增长期运行的 systemd 服务。

- 入口：项目根目录 `python3 scripts/stage0.py verify`、`prepare`、`demo`。脚本会自动转到项目 `.venv`。依赖安装使用 `uv sync --locked` 和 `npm ci --prefix apps/agent-runner`；Python 3.12/Linux x86_64，Node.js 22.19+。
- `prepare` 使用新项目独立环境中的 Docling 2.150.0、RapidOCR 3.10.0、CPU PyTorch 2.7.1、FastEmbed 0.9.1。本机使用已有 Hugging Face 文档模型缓存与只读的 `runtime/fastembed-cache/fast-bge-small-zh-v1.5` 权重；没有调用参考项目 Python 环境，也没有修改其数据。
- `demo` 临时启动 `http://<tailscale-ip>:18110` 的检索 API。地址由 `tailscale ip -4` 动态发现，端口可用 `.env` 的 `RESEARCH_API_PORT` 修改。`/health` 只返回状态，业务接口为 `POST /internal/capabilities/search_documents`，需要 Bearer 服务凭证。
- 未设置 `RESEARCH_SERVICE_TOKEN` 时，演示进程生成临时值并传给子进程，不写入配置或输出。独立启动 API 时需要设置该值。接口当前仅允许三份合成文档，不提供任意文件访问。
- 根 `.env` 使用 `CPA_BASE_URL`、`CPA_API_KEY`；`RESEARCH_MODEL` 默认 `gpt-6-luna`，还允许 `gpt-6.1-sol`。Pi agent-core/ai 锁定为 0.83.0，当前通过 CLI 嵌入调用，没有 runner 监听端口。
- 真实验证：文本 PDF 第 2 页的 A=12 小时、扫描 PDF 第 1 页的 B=8 小时、DOCX 第 3 段的 23°C 均解析并定位；6 个本地检索用例通过。模型演示 2 次请求、1 次检索、2 条正文引用，约 6.4 秒。
- 产物：`artifacts/stage0/documents.json`、`pi-live.json`；额外只读入口检查为 `model-probe.json`、`search-probe.json`。这些本机记录及模型缓存不提交 Git。可学习的结果摘要保存在 `docs/stage-0-report.md`。
- 演示退出后临时 API 自动关闭，本次已确认 18110 不再监听。常驻的参考项目服务未重启或变更；未验证另一台 Tailnet 设备访问。
- 已知限制：使用小型内存向量检索，尚无 FTS/Qdrant 持久索引和业务网页；同步 BGE 计算不能被线程池立即取消，截止时间检查在计算前后进行；CPA 未公开真实上下文上限；搜索入口测试不等于联网 Agent 或网页读取已完成。

## 自研项目阶段 1：文档问答工作台

记录日期：2026-11-16。阶段 1 工作台与参考项目、阶段 0 演示相互独立。

| 服务 | 地址 | 运行方式 |
| --- | --- | --- |
| 网页与 API | [http://<tailscale-ip>:18111/](http://<tailscale-ip>:18111/) | `research-agent-app.service` 用户服务，已启用自启动 |
| Qdrant | `http://<tailscale-ip>:18112` | `research-agent-qdrant` Docker 容器，`qdrant/qdrant:v1.20.1`，`unless-stopped` |

网页是单用户 Tailnet 体验环境，没有账号登录。API 检查配置的 Host，拒绝跨站来源的修改请求。Qdrant 需要独立 API key，不把凭证交给浏览器。已从本机 Tailscale 地址验证真实 HTTP 和 Chrome 操作；没有声称从另一台 Tailnet 设备或实体手机完成验收。

### 启动与维护

应用单元在 `~/.config/systemd/user/research-agent-app.service`，仓库副本在 `deploy/research-agent-app.service`。工作目录是项目根目录，入口为 `.venv/bin/python scripts/stage1.py serve`，Node.js 路径明确为本机 `v24.14.1`。单元使用 `KillMode=control-group`，防止停止服务后留下入库或模型子进程。根 `.env` 由应用读取，不复制密钥进单元文件。

```bash
systemctl --user status research-agent-app.service
journalctl --user -u research-agent-app.service -n 60 --no-pager
systemctl --user restart research-agent-app.service

# 网页改动后构建即可；后端改动后重启应用
npm run build --prefix apps/web

# 向量数据库由独立 Compose 文件管理
docker compose --project-directory . --env-file .env -f deploy/compose.yaml ps
```

在新环境首次启动前，先由运行应用的用户创建目录，再启动 Docker：

```bash
mkdir -p data/stage1/qdrant
docker compose --project-directory . --env-file .env -f deploy/compose.yaml up -d
```

Compose 不自动创建缺失的挂载路径，避免 Docker 把应用的 SQLite 父目录创建成 root 所有。本次部署修正了首次创建的 `data/`、`data/stage1/` 所属用户；Qdrant 文件自身仍由容器管理，未移动或清空索引。容器和应用都只绑定 Tailscale 地址。

### 配置与数据

- 根 `.env`：沿用 `CPA_BASE_URL`、`CPA_API_KEY`，新增 `RESEARCH_BIND_HOST`、`RESEARCH_APP_PORT=18111`、`RESEARCH_DATA_DIR=data/stage1`、`RESEARCH_QDRANT_URL`、私密 `RESEARCH_QDRANT_API_KEY` 和 `RESEARCH_QDRANT_COLLECTION=research_stage1`。模板为 `.env.example`；实际密钥未提交 Git。导出的环境变量优先于 `.env`，用于隔离评测。
- 模型：Pi agent-core/ai 仍为 0.83.0；固定 RAG 使用无工具生成，实际 CPA 模型为 `gpt-6-luna`，允许配置 `gpt-6.1-sol`。每个答案最多一次模型请求，不自动重试；显式“重试”创建新任务。
- `data/stage1/metadata.sqlite`：资料库、文档、证据、FTS5 与有效索引代次。
- `data/stage1/application.sqlite`：对话、任务、消息、SSE 事件。两份数据库均使用 WAL，同目录的 WAL/SHM 是运行数据，不应在运行中单独删掉。
- `data/stage1/documents/<id>/original.*`：原始文件；`generations/<id>/parsed.json` 保存结构化解析。文件按应用生成的 ID 放置，未使用用户文件名拼接磁盘路径。
- `data/stage1/qdrant/`：持久化向量存储。新阶段独立集合与命名空间，不使用参考应用的索引。
- 权重：复用本机只读的 `runtime/fastembed-cache/fast-bge-small-zh-v1.5`，Docling/OCR 使用自研项目 `.venv` 与已有缓存；没有改动参考项目环境。`RESEARCH_EMBED_MODEL_PATH`、`RESEARCH_EMBED_CACHE_DIR`、`RESEARCH_RAPIDOCR_MODEL_DIR` 可显式指定路径。

### 已验证的行为

- 34 项 Python 检查、10 项 Pi 检查和 TypeScript 类型检查通过。12 份真实解析的合成文件、30 道固定问题验证了 21/21 必需证据召回、21/21 引用可定位、10/10 无答案拒答；27 次实际模型请求，无单题二次生成。
- 主服务示例资料库含三份电池试验文件。部署后真实回答 A=12 小时、B=8 小时、温度=23°C，共 3 处引用、1 次模型请求；用时约 4.17 秒，其中首次加载向量检索约 0.51 秒。原始结果在 `artifacts/stage1/demo-library.json`。
- Chrome 真实上传、选择范围、SSE 回答、PDF 第 2 页、历史刷新均已验证。窄屏使用浏览器 390 px 视口验证，不等同于实体手机测试。
- 独立 18115 临时服务完成硬中断、父进程退出后解析子进程停止、重启标记中断、显式重试、去重、运行中取消、SSE 按事件号续传、删除原文入口失效；没有调用模型。记录在 `artifacts/stage1/lifecycle-a1fa5320a61a4bb78923ccf4558f8f24/result.json`，临时服务与其 Qdrant 集合已清理。
- 真实检索将评测进程的向量库地址改为不可连接端口后，仍能以 FTS5 完成检索并标记降级。没有停止主向量服务来模拟故障。报告在 `artifacts/stage1/retrieval.json`。
- 30 问模型评测使用隔离的 `artifacts/stage1/eval-state`、`research_stage1_api_eval` 集合和 18114 端口；主资料库没有混入评测资料。原始输出与逐条代理复核在 `answers.json`、`claim-review.json`，可读版本为 [评测记录](stage-1-evaluation.md)。
- 浏览器另验证上传传输失败后的重试、扫描 PDF 入库取消/重试、损坏 TXT 的失败提示、DOCX 第 3 段与下载、删除后的历史片段提示。断网通过 Playwright 模拟，后续上传和任务操作连接真实后端；没有把模拟错误处理当作真实模型成功。验收完成后 18114 临时评测服务已关闭，原始评测数据保留。

### 已知限制

文档删除是逻辑删除：新查询、原文和证据入口立即失效，废弃向量由后台清理；磁盘原文件和历史解析仍保留，尚未实现物理擦除。模型生成只收到当前问题和检索片段，不具备历史指代理解。入库和回答各一个 worker；服务重启后未完成任务显示中断，需用户显式重试，无法继续半截流。

本机同步 Embedding 计算会先返回再完成取消；解析和模型进程可直接终止。扫描/表格评测只覆盖清晰合成样本。精确 PDF 高亮、多用户权限、并发压测、备份恢复和联网研究尚未验收。已有参考项目服务未因此重启或变更。

PDF 内嵌预览按常见 A4/Letter 页面估算初始缩放，可手动修改；非标准或横向页面可在新标签页使用浏览器原生阅读器。前端构建通过，Vite 对 lucide-react 的 `use client` 指令产生提示；本项目是纯客户端页面，没有因此启用服务端组件，实际页面已验收。

## 自研项目阶段 2A：文档与网页查证

记录日期：2026-11-17。仍使用 `research-agent-app.service`、18111 网页/API 和原有 Qdrant 18112。已更新前端并重启应用，Qdrant 与参考项目未重启。服务继续只绑定 `<tailscale-ip>`，启动/停止命令沿用上节。

### 当前配置与数据

- 根 `.env` 设置 `RESEARCH_MODEL_PROVIDER=deepseek`、`RESEARCH_MODEL=deepseek-flash`、`DEEPSEEK_BASE_URL=https://api.deepseek.com`，使用用户已提供的 `DEEPSEEK_API_KEY`。原密钥值未改动，CPA 字段保留但新应用不会自动回退。
- Pi agent-core/ai 0.83.0。模型显式关闭 thinking、使用 Chat Completions 的 `max_tokens`。普通文档问答最多一次生成；Agent 最多 6 次模型请求、12 次工具、180 秒，第六次预留给已有证据合成。网页与模型请求均无自动重试。
- Search/Fetch 独立接口固定访问 `https://api.deepseek.com/v1/tools/search`、`/v1/tools/fetch`，不使用 SearXNG。参考项目 Local Deep Research 的原有搜索服务不属于此应用的依赖。
- 继续使用 `data/stage1` 和 `research_stage1` 集合，保留旧资料库。新增 `data/stage1/web.sqlite`，保存任务内候选、网页 Markdown 快照、每次抓取记录及段落证据；应用库继续保存任务和实际调用事件。WAL/SHM 按 SQLite 正常运行方式管理。
- 升级前通过 SQLite backup 保存 `metadata.sqlite` 和 `application.sqlite`，旧前端也留存于 `artifacts/stage2a/pre-deploy-backup/`。清单只记录旧的非秘密模型选项，不复制 `.env`。此备份不含全部原文件与 Qdrant，不作为完整灾难恢复备份；回滚数据库前须先保存升级后新增的数据。
- 主资料库新增 **「阶段2A示例 · 接口设计核验」**，包含明确标注为合成资料的旧设计草案及一条已完成的文档/官网冲突查证，方便直接回看。

### 验证结果

- 全量 70 项 Python 测试、16 项 Pi 测试、类型检查和前端构建通过。10 道开发题最终都产生终态答案或预期拒答，45 条引用可定位；内容复核 7 题通过、3 题部分通过。保留 16 次尝试与首次失败，详见 [评测记录](stage-2a-evaluation.md)。
- 主服务真实示例：6 次模型、6 次工具、6 条引用，正确比较草案 512 与官方 128 字符；浏览器确认来源快照和外部链接。升级前的 10 条历史消息逐行摘要一致，4 个旧引用仍可打开。
- DeepSeek 固定 RAG 回归：一次模型请求、三条引用，回答 12 小时、8 小时、23°C，旧客户端不提供 `mode` 仍按 RAG 执行。
- 真实隔离服务重启后 10 份任务 trace 不变；SSE 事件号续接一致。取消、服务撤销、额度、网页变化和 provider 故障采用可控响应验证。未声称外部供应商停止计费或从另一台 Tailnet 设备验收。
- Playwright 两项测试通过，区分合成协议验证与真实已保存混合回答。额外只读复查主服务、纯文档历史、预算失败及移动视口；没有把合成响应当作真实模型成功。

### 隔离复现

验收临时服务 18114 已关闭，数据及 `research_stage2a_eval` 向量集合保留供复查。需要重现时，在根目录运行以下命令，确认 18114 空闲且依赖、权重与根 `.env` 已就绪：

```bash
RESEARCH_APP_PORT=18114 \
RESEARCH_DATA_DIR=artifacts/stage2a/eval-state \
RESEARCH_QDRANT_COLLECTION=research_stage2a_eval \
RESEARCH_WEB_DIST=artifacts/stage2a/web-dist \
RESEARCH_MODEL_PROVIDER=deepseek RESEARCH_MODEL=deepseek-flash \
HF_HUB_OFFLINE=1 .venv/bin/python -m apps.api.stage1
```

`HF_HUB_OFFLINE=1` 只适用于已准备权重的本机。若隔离前端产物已清理，可省略 `RESEARCH_WEB_DIST` 使用已构建的 `apps/web/dist`。另一终端运行 `scripts/eval_stage2a.py --base-url http://<tailscale-ip>:18114`，相同输出文件不会自动重复模型请求；新的评测输出或显式重试会消耗额度。结束后 Ctrl+C 停止临时服务，不改主服务端口或日常数据库。

### 已知限制与停止点

本阶段是有预算的单题查证，没有长期研究计划、研究笔记或长报告，也不传入跨问题会话历史。取回网页全文不代表模型已经读到每个段落；相近接口与引用内容仍需要人工核对。正文中夹带指令不能改变后端权限，但测试不构成全面防注入证明。

DeepSeek Fetch 仅返回标题与正文，本地无法检查远端实际 DNS 解析、最终 URL 和逐跳重定向；只检查提交地址、任务范围、大小和期限。网页 Markdown 快照可能缺少动态内容。日期筛选依据 Search 的发布日期元数据，缺失日期的结果在设置日期限制时被过滤。

自研应用仍是单用户 Tailnet 体验环境，未完成并发压测、远端设备验证和完整备份恢复演练。阶段 2A 已完成并停止，未启动阶段 2B。

## 自研工作台：阶段 2B（2026-11-18）

- **日常入口**：[Tailscale 工作台](http://<tailscale-ip>:18111/)；应用由 `research-agent-app.service` 用户单元运行，Qdrant 继续在 18112。根 `.env` 的 `DEEPSEEK_API_KEY`、DeepSeek 模型与 Search/Fetch 配置沿用 2A，网页默认关闭。没有改变现有 Qdrant 集合、参考项目服务或实际 `.env`。应用仅面向单用户 Tailnet 体验；验证来自本机 Tailscale 地址及 Chrome 桌面/窄屏视口，未做另一台设备实测。
- **保存位置**：`data/stage1/application.sqlite` 中 `research_work` 和已有的任务、消息、事件表共同保存工作区与报告。文档原始材料和 `metadata.sqlite`、网页快照 `web.sqlite` 均沿用原路径。新研究任务跑在单一受控 Pi 会话中，公开轨迹、研究成果和引用接口区分运行状态与报告完整性。
- **上线与旧数据**：在无排队或运行中任务时，先对 `application.sqlite`、`metadata.sqlite`、`web.sqlite` 做 SQLite 在线备份，保存旧前端与新旧核对摘要于本机 `artifacts/stage2b/pre-deploy/`（不进 Git）。替换已通过验收的静态资源，重启原应用单元。旧 16 条消息逐条内容哈希相同，原有 18 个不同证据入口升级前后均返回 200。备份不含全部原始文件和向量库，不能视作全套恢复演练；回滚前须单独保全升级后产生的用户数据。
- **可学习案例**：资料库 `阶段2B示例 · 电池验收复核`，任务 `e434456996464dd7885d648eb447b7d6`。专用资料库里只有两份合成试验记录。主服务实际运行 5 次 DeepSeek 模型请求、6 次工具操作；复验 6.9 h 未达到 7.0 h，引用 4 个片段。再用浏览器只读打开已有对话、核对 E4、下载带段落定位的 Markdown 并刷新，前后都是 23 条轨迹事件、无写请求。原始本机验收记录是 `artifacts/stage2b/main-demo.json`、`main-browser.json`；[报告副本](assets/stage-2b-battery-example.md)由下载获得。
- **验证**：83 项 Python、31 项 Pi 测试、TypeScript 检查和前端构建通过。5 项 Chrome 用例通过，包括 2A 回归、2B 合成取消与失败，以及真实已保存记录（桌面和 390 px 窄屏）。离线按 JSON Schema 重放了 40 个研究请求、40 份工作区、1,078 条事件；另在隔离服务重启前后比较过 20 个既有研究任务的笔记/报告与轨迹，均逐字节规范化匹配。模型、工具、不同 URL、时间与取消边界另有离线反例。十题的语义评审与调用花费分开记在[评测记录](stage-2b-evaluation.md)。

重新启动隔离评测服务时，使用项目根目录与根 `.env`，同时覆盖下列变量；不指向日常 SQLite 或集合。用同一端口前先确认没有其他进程使用它。`HF_HUB_OFFLINE=1` 只约束本地权重读取，不能阻止显式的 DeepSeek 测试消费。临时前端构建在 `artifacts/` 下，不覆盖日常网页。

```bash
npm --prefix apps/web run build -- --outDir "$PWD/artifacts/stage2b/web-dist"
RESEARCH_APP_PORT=18114 RESEARCH_DATA_DIR=artifacts/stage2b/eval-state \
RESEARCH_QDRANT_COLLECTION=research_stage2b_eval RESEARCH_WEB_DIST=artifacts/stage2b/web-dist \
RESEARCH_MODEL_PROVIDER=deepseek RESEARCH_MODEL=deepseek-flash HF_HUB_OFFLINE=1 \
.venv/bin/python -m apps.api.stage1
```

评测结束后停止 18114 临时服务，保留本地评测数据库及原始记录供回读。日常 18111 继续运行。无需新建用户服务或更改 `.env`。阶段 3 的检查点续跑、版本化报告和完整恢复演练尚未实施。

## 自研工作台阶段 3

2026-11-19 已更新常驻网页和 API。服务仍由 `research-agent-app.service` 启动，网页/API 绑定本机 Tailscale 的 18111，Qdrant 使用 18112。检查服务可用 `systemctl --user status research-agent-app.service`，健康检查地址为 [工作台健康状态](http://<tailscale-ip>:18111/health)。数据目录沿用 `data/stage1/`，模型、联网和服务配置仍从项目根目录的 `.env` 读取。

- **本次切换**。确认无活动任务、停止应用后，先留存原前端与应用数据冷备份，再更换前端并启动新版本。原有 22 条消息的内容校验值一致，18 个旧任务及 10 段旧对话可查，53 个旧引用接口保持原响应，3 份旧报告的内容校验值一致。切换前的本地副本位于 `artifacts/stage3/pre-deploy/`。
- **打开已有示例**。选择资料库「阶段2B示例 · 电池验收复核」，打开已有对话。版本 1 的试验结论和引用保持原样。为本次验收显式生成一次版本 2。浏览器实测可切换、导出不同格式、刷新后打开任务列表。重新研究会发起新尝试，平常回看只需选版本。
- **任务与费用**。`GET /api/questions/receipt` 用于提交后按原编号找回任务。`GET /api/tasks/{id}/resume` 查询能否续跑，`POST` 同一路径显式发起。`history` 查看尝试和版本，`usage` 查看逐次模型用量和耗时。根目录的 `RESEARCH_MODEL_PRICING` 是可选 JSON，按完整模型名设置币种及各类 token 的每百万单价，格式见[配置示例](../.env.example)。目前日常环境未配置模型单价，页面仍可查看调用数和已返回的用量，金额显示无法估算。搜索、抓取和峰谷差价需另外核对。[DeepSeek 官方定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)
- **备份与恢复**。备份时停止写入同一数据目录的进程。恢复到新的空目标路径，以独立集合重建向量，再核对原件、报告、检查点和原证据 ID。日常环境的冷副本可能含用户资料，保存在被 Git 忽略的私有目录。实际演练使用合成资料的另一份备份。[备份命令](stage-3-backup.md)与[恢复验收结果](stage-3-acceptance.md)。
- **演练服务**。18114 用于跨设备与真实模型测试，18116 用于读回恢复副本，18123 用于进程故障测试。演练后这三个监听均已关闭，日常 18111 与 18112 保持可用。服务仍定位为单用户 Tailnet 应用。

## 逐段核对与 SQLite 选型演示

2026-11-21 在既有 18111 工作台更新。先构建前端到独立目录，确认无活动任务，停应用，用项目备份脚本保存 SQLite 和原件（校验 20 个文件），留存旧静态资源，再启动原 systemd 单元。备份与本机运行明细在 `artifacts/report-review/`，不含 Qdrant 向量备份。两次调研结束后，部署前 20 个任务、23 条消息和 10 个会话的旧行哈希全部一致。Pi runner 每次任务随 Node 子进程启动，第二版演示使用了更新后的工具定义。

- **回看**。打开「演示 · SQLite 日志模式选型」的已有会话。核对面板按已选尝试的 ID 读取 `GET /api/tasks/{id}/report-review`。选择「生成新版报告」会明确发起另一轮研究。[演示材料与复现](../examples/sqlite-journal/README.md)
- **验证**。118 项 Python 测试、35 项 Pi 测试、类型检查和前端生产构建通过。4 项 Chromium 受控用例覆盖核对入口与切版。部署后从本机 Tailnet 地址用 Chromium 真实提交、生成新版，并分别只读回看两版的笔记、逐段引文、网页原文与三种格式下载。另用电池历史会话核对了切回第一版后显示的实际笔记。[两次任务与证据定位](../examples/sqlite-journal/run.json)
- **边界**。逐段核对使用保存的摘录做数字匹配，正确推导的数字也可能触发提示，定性错引仍需读原文。本轮使用本机浏览器和本地 SQLite 实验，未测试多机 NAS 写入、并发吞吐或实际账单。

## 2026-11-22 外部真实问题及长问题输入

常驻服务 `research-agent-app.service` 继续在本机 Tailscale 的 18111 提供工作台。先部署 `3a96fd8` 的文档切分、整源阅读和 Pi 工具说明，再部署 `906a0a0` 的深度调研输入。后一次前端生产构建在隔离目录完成，切换时留存原静态目录。两次都在无活动任务时停应用并按备份脚本保存原件与 SQLite，分别校验了 20 和 23 个文件。没有自动重建已有文档或向量集合；新上传和显式重建使用新切分，历史报告仍能查看当时的证据。[备份与恢复](stage-3-backup.md) · [本机切换记录](../artifacts/external-eval/validation/)

最初的 22 条任务、26 条消息和 11 个对话，在五次浏览器尝试结束后逐行哈希一致。另为对照各起两份旧、新服务，四个隔离端口及 Qdrant 集合都与日常环境分开。评测结束后已停这四个临时服务，题单、成绩和发布原稿在仓库，回执、快照和完整轨迹在本机归档。常驻工作台可直接打开「演示 · Python 3.6 任务取消与异常处理」与原 SQLite 演示。[外部评测与复验](external-evaluation.md) · [浏览器实跑入口](../examples/asyncio-cancellation/README.md) · [旧数据校验](../artifacts/external-eval/validation/history-check.json)

## Python LangGraph 运行时切换（2026-11-24）

`uv sync --locked` 安装 Python 运行时。工作台启动时读取根目录 `.env` 的 `RESEARCH_RUNNER`，可设 `langgraph`（默认）或 `pi`。Pi 回退还需要 `npm ci --prefix apps/agent-runner` 安装的依赖和 Pi 支持的模型；两端共同实测了 DeepSeek。可在当前任务结束后应用配置并重启。已有 SQLite 业务断点、原文、任务尝试、报告版本与导出沿用现有数据目录。历史报告的「逐段核对」仍按该版本的原文计算。

本次实测在临时 Tailscale 工作台和独立的 SQLite/Qdrant 数据上进行，覆盖 18124、18125 和 18126，验收结束后已关闭。日常 18111 服务没有作为本次验收的写入目标。切换、回退、状态图和验收结果见[运行时设计](langgraph-runtime.md)和[对照记录](langgraph-acceptance.md)。

## 独立 MCP 服务验收

2026-11-24 已在本机 Tailscale IPv4 临时端口验证独立 MCP 服务。官方客户端通过 Bearer 鉴权，发现六个工具，使用本地 CPU 模型和隔离 Qdrant 集合检索合成文档并按游标补读，返回 `degraded=false`。未授权 HTTP 请求返回 401，默认网页调用返回 `WEB_DISABLED`。验收后已关闭临时服务并清理测试集合。日常启动、范围配置与会话限制见 [MCP 运行说明](mcp.md)。
