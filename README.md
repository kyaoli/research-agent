# Research Agent

一个面向复杂文档问答、联网查证与多轮深度调研的 **Agent 研究工作台**。支持将本地文档与授权网页纳入同一任务范围，生成可溯源、可逐段核对、可版本回溯与中断恢复的带引用调研报告。

Python 负责文档解析、混合检索、证据管理与主运行时（默认 **LangGraph**，支持无缝切换至 **Pi Agent Runner** 对照/回退）；React 前端提供工作台交互、流式进度展示、原文定位高亮与逐段核对面板。

---

## 核心特性

- **账号与私有工作区**：注册账号或一键体验 Demo。公共示例库可供提问，每位用户单独持有会话、任务、研究笔记和报告。
- **三种递进式研究模式**
  - **文档问答（RAG）**：固定检索流程，快速基于资料库生成带原文引用的回答。
  - **Agent 查证**：模型自主决定多轮检索、补读原文段落，并可在授权范围内按需联网搜索与抓取正文（仅抓取成功的正文可成为网页引用）。
  - **深度调研（Deep Research）**：将复杂问题拆解为子问题，边查边记录结构化发现、冲突与证据缺口，在预算约束内完成多轮调研并综合生成带完整引用的 Markdown 报告。
- **证据可溯源与逐段核对**
  - 本地文档与网页证据受同一任务范围隔离管理；支持点击引用直接回到原文片段。
  - 提供报告逐段核对机制，可自动标注缺引用段落及需复核的数字声明，并支持下载 Markdown、PDF 与 Word。
- **中断恢复与报告版本管理**
  - 断线重连后可恢复实时进度；任务中断时若已落盘笔记与有效来源，可基于已有中间产物继续研究。
  - 已发布报告保留历史版本，可随时回看、比对不同版本引用的原文片段而无需重新推理。
- **双运行时与 MCP 集成**
  - 默认采用 Python **LangGraph** 运行时，支持通过 `RESEARCH_RUNNER=pi` 一键切换至 TypeScript Pi Agent Runner，共用同一数据库与业务断点。
  - 内置独立 **MCP Server**（支持本地 `stdio` 与带 Bearer 鉴权的 Streamable HTTP），可将资料库检索、原文补读与受控联网能力暴露给外部 Agent 客户端。

---

## 系统架构与目录结构

```text
├── apps/
│   ├── api/                 # FastAPI 服务层（REST/SSE、任务调度与数据持久化）
│   ├── langgraph_runner/    # 默认 Python LangGraph 运行时（工具循环、熔断、报告核验与修复）
│   ├── agent-runner/        # TypeScript Pi Agent 对照运行时（固定 RAG 与自主工具循环）
│   ├── mcp/                 # 独立 MCP Server（stdio / Streamable HTTP）
│   └── web/                 # React + TypeScript 研究工作台前端
├── packages/
│   ├── research_core/       # 文档解析（Docling）、混合检索（BM25 + 向量 + RRF + 重排）与证据管理
│   └── contracts/           # 跨模块数据契约定义
├── evaluation/              # 外部评测集与 Rubric Judge 校准脚本
├── examples/                # 端到端完整案例（原始输入、多版本报告与核验记录）
├── scripts/                 # 启动、离线验证与各阶段评测入口
└── docs/                    # 架构设计、运行时状态图、消融实验与阶段评测报告
```

---

## 评测与工程验证

项目包含完整的离线验证、检索消融与端到端质量评测体系：

| 评测维度 | 说明与报告入口 |
| --- | --- |
| **混合检索消融** | 覆盖中英文及跨语言检索，对比 BM25、纯向量、RRF 与 CPU 重排的排序质量与延迟 → [检索消融报告](docs/retrieval-ablation.md) |
| **外部原问与双运行时回归** | 14 道外部原问两版报告逐题得分、LangGraph 全量回归与真实模型验收 → [外部评测](docs/external-evaluation.md) · [LangGraph 全量回归](docs/langgraph-e2e-evaluation.md) |
| **Judge 校准与逐段核对回放** | 28 份冻结报告的双模型 Rubric Judge 混淆矩阵校准，以及报告数字/引用核验离线回放 → [Judge 校准](docs/judge-calibration.md) |
| **中断恢复与端到端案例** | 刷新、取消、续跑与版本回溯实测；附完整端到端案例 → [中断恢复实测](docs/stage-3-acceptance.md) · [SQLite 日志模式选型案例](examples/sqlite-journal/README.md) · [Python 3.6 异常取消案例](examples/asyncio-cancellation/README.md) |

---

## 快速开始

### 环境要求

- Linux x86_64、Python 3.12（`uv`）、Node.js 22.19+（`npm`）
- Docker Compose（PostgreSQL 16、Qdrant、Redis 7）

### 1. 安装依赖与构建前端

```bash
uv sync --locked
npm ci --prefix apps/agent-runner
npm ci --prefix apps/web
npm run build --prefix apps/web
```

### 2. 配置环境变量

复制 `.env.example` 为根目录 `.env` 并填入模型与服务配置（默认配置支持 DeepSeek，联网搜索与抓取同样通过配置项控制）：

```bash
cp .env.example .env
```

将 `RESEARCH_BIND_HOST` 设为本机 `tailscale ip -4` 的结果，为 Qdrant、PostgreSQL 和 Redis 分别生成随机凭据。将 `RESEARCH_POSTGRES_PASSWORD` 与 `RESEARCH_REDIS_PASSWORD` 分别设为随机十六进制字符串，在同一份 `.env` 填写对应连接串。

```dotenv
RESEARCH_DATABASE_URL=postgresql://research_agent:<同一数据库密码>@<Tailscale IPv4>:18113/research_agent
RESEARCH_REDIS_URL=redis://:<Redis 密码>@<Tailscale IPv4>:18128/0
```

已有单用户数据时，先按阶段验收文档迁移，再启动新版。[迁移与验收](docs/postgres-tenancy.md)

### 3. 启动服务

```bash
# 启动 Qdrant（18112）、PostgreSQL（默认 18113）和 Redis（默认 18128）
mkdir -p data/stage1/qdrant
docker compose --project-directory . --env-file .env -f deploy/compose.yaml up -d

# 启动 Web 工作台与 API（默认端口 18111）
python3 scripts/stage1.py serve
```

独立部署可在不同终端运行以下命令。两个 API 和各 Worker 共用根目录配置、业务库、检索目录与向量集合。

```bash
.venv/bin/python -m apps.api.stage1 api --port 18111
.venv/bin/python -m apps.api.stage1 api --port 18121
.venv/bin/python -m apps.api.stage1 worker --fast-workers 2 --slow-workers 0 --ingest-workers 1
.venv/bin/python -m apps.api.stage1 worker --fast-workers 0 --slow-workers 2 --ingest-workers 0
```

多用户权限、调度与 Prometheus 采集见[在线架构](docs/multi-user-architecture.md)，四组并发对照数据见[压测报告](docs/load-test-report.md)。车道容量、租约恢复、Redis 降级与故障验收见[阶段 2 技术验收](docs/stage2-workers-redis.md)。

启动后在浏览器打开 `http://<RESEARCH_BIND_HOST>:18111/`，注册、登录或点击「一键体验 Demo」后即可**创建资料库 → 上传文档 → 等待可检索 → 选择模式提问 → 点击引用核对原文**。

### 4. 离线验证与评测复现

```bash
# 离线自动化检查（不消耗聊天模型额度）
python3 scripts/stage1.py verify

# 真实文档、Embedding 与 Qdrant 检索评测（不调用聊天模型）
.venv/bin/python scripts/eval_retrieval.py

# 离线复现报告数字核对单元测试
.venv/bin/python -m pytest -q tests/core/test_report_review.py
```

---

## 延伸文档

- **架构与设计**：[架构与路线图](docs/architecture-and-roadmap.md) · [LangGraph 运行时与切换说明](docs/langgraph-runtime.md) · [MCP 工具与鉴权](docs/mcp.md) · [参考项目分析](docs/reference-analysis.md)
- **阶段技术报告**：[阶段 0 · 工具循环](docs/stage-0-report.md) · [阶段 1 · 文档检索问答](docs/stage-1-report.md) · [阶段 2A · 联网查证](docs/stage-2a-report.md) · [阶段 2B · 深度调研](docs/stage-2b-report.md) · [阶段 3 · 中断恢复与版本管理](docs/stage-3-report.md)
- **运维与部署**：[部署记录](docs/deployment.md) · [备份与恢复说明](docs/stage-3-backup.md)
