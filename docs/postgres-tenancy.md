# 阶段 1 验收 · PostgreSQL 业务库与多租户访问控制

验收日期为 2026-11-30，基线为发布仓提交 `5a60458`。本次只在隔离的数据目录、PostgreSQL 16.15、Qdrant 和测试端口上运行。既有部署保持在线，尚未执行生产切换。

## 数据与授权边界

| 位置 | 数据与约束 |
| --- | --- |
| PostgreSQL `users`、`sessions` | 用户名规范化并唯一；密码使用独立随机盐与 scrypt（N=32768，r=8，p=3）。客户端取得 32 字节随机令牌，数据库仅保存 SHA-256 摘要、用户外键与七天有效期。登出删除当前令牌。 |
| `conversations`、`tasks` | 两表显式持有 `owner_id`。会话与任务的组合外键约束归属。按用户、资料库及创建时间索引。问题提交锁定会话行，并通过 `(conversation_id, request_key)` 保留回执。同 key 不同内容返回 409。 |
| `messages`、`run_events` | 消息经会话归属，事件经任务归属。消息相同时间戳按导入顺序排列。任务状态、消息和事件在同一事务提交；`(task_id, seq)` 为事件主键。`after` 和 `Last-Event-ID` 可从上一个已收序号继续。 |
| `research_work`、`research_checkpoints` | 按任务保存研究笔记、证据和检查点版本。重试和续跑继承原所有者，保留尝试链。每个前驱只允许一个直接后继。 |
| `application_library`、`legacy_import` | 前者将业务库绑定到检索目录的持久 namespace。后者记录迁移输入、归属、行数与目录发布状态。 |
| 检索目录 | `metadata.sqlite` 的 `core_knowledge_bases` 增加 `owner_id`、受限枚举 `visibility` 及索引。文档、代次、FTS5、证据和原文件沿用旧格式。Qdrant、RRF、重排、原子代次发布均沿用原管线。网页快照继续位于 `web.sqlite`。 |

生产入口要求 `RESEARCH_DATABASE_URL`。旧单测显式注入目录型 SQLite 适配器，使用正常的用户和会话凭证。PostgreSQL worker 领取任务使用 `FOR UPDATE SKIP LOCKED`；涉及事件、笔记或重试的变更锁定父任务，首次派发入库通过文档级事务锁去重。任务读操作在一致的事务快照中进行。业务库和本地检索目录分别提交，上传派发失败会保留原件，并允许通过重复上传恢复。

| 入口或资源 | 实际策略 |
| --- | --- |
| Web 与 API | `POST /api/auth/register`、`login`、`demo` 设置会话，`GET /api/auth/me` 返回当前用户，`POST /api/auth/logout` 吊销会话。Cookie 使用 HttpOnly、SameSite=Strict、Path=/api，HTTPS 请求设置 Secure。程序客户端可提交同一令牌作为 Bearer。API 响应禁止共享缓存。 |
| 知识库、文档、证据 | 列表和库详情只对自己的库及 public_demo 可见。上传、删除、重建先校验写权限。原文件 GET/HEAD、证据和高亮均校验所属知识库。网页证据先解析读取记录的 task_id，再验证任务所有者。 |
| 会话、任务、报告 | 私有成果仅对发起者可见，即便问题来自公共资料库。详情、回执、研究笔记、轨迹、SSE、用量、报告核对、历史、下载及变更均受同一归属规则保护。SSE 发事件或心跳前复查会话有效性。 |
| 返回码 | 未认证返回 401。他人私有资源和不存在资源返回相同的 404 响应；尝试修改公共示例库返回 403。自己的私库目前提供创建、列表与详情；对库对象本身调用 PUT/PATCH/DELETE 返回 405 和 Allow: GET。选择自己可见但不属于当前知识库的文档也会被拒绝。 |
| Demo | 一键入口为每次访问创建独立访客，首次使用时确保存在公共示例库。公共库允许浏览与在个人会话中提问；访客也可以创建自己的私库。访客退出后无密码找回，长期保存工作应使用注册账号。新部署的示例库初始为空，运维可通过迁移提供示例文档。 |
| 内部 Agent、MCP | 内部工具桥只接收当前任务的专用令牌，并限制在该任务冻结的来源范围。MCP 的 stdio 身份由进程配置固定；HTTP 单独使用实例 Bearer。授权上限是绑定用户可读库与配置白名单的交集，通配符冻结启动时的文档集合。MCP 凭证轮换和工作台登出分别管理。[MCP 配置](mcp.md) |

## 新部署、迁移与备份

新部署按 [README](../README.md) 配置项目根目录的 `.env`。PostgreSQL 使用 Compose 命名卷，默认映射到配置的 Tailscale IPv4 的 18113 端口。改端口时同时更新 DSN。一个工作台独占一份 PostgreSQL 库或 schema、一个检索数据目录及其向量配置。

旧版升级需先停止旧写入或取得同一时点的离线副本。保留旧业务库、元数据、网页库、原文、解析文件与匹配的向量集合。在新 PostgreSQL 与新检索目录上迁移：

```sh
.venv/bin/python scripts/migrate_application.py \
  --source /path/to/stopped-single-user-copy \
  --target /path/to/new-library-directory \
  --owner alice --create-owner
```

1. 将根目录 `.env` 的 DSN 指向独立空业务库。目标目录的父目录须存在。首次可用 `--create-owner` 从终端安全提示输入账号密码；复用已有普通账号时省略该参数。请在启动新版 API 前迁移，以免先绑定到另一份空资料库的 namespace。
2. 默认把历史会话、任务与所有资料库归给该账号，资料库为私有。明确需要公开旧资料时加 `--public-demo`；该开关公开整批资料库的文档、原件和本地证据。历史会话、报告和网页读取仍归指定账号。
3. 脚本锁定旧工作台目录，在临时目录取得 SQLite 备份，核对原文件摘要和完整性，按依赖顺序逐表导入。旧 ID、JSON、时间、`request_key`、事件序号和版本关系均保留。目标业务表非空、schema 不兼容、namespace 冲突会阻止导入。数据库事务与目录原子重命名之间的中断可使用相同源、目标、用户和可见性重试；已创建的账号无需再次注册。若目录已发布但最终状态未写入，重试先核对目标文件摘要，再补记发布状态。
4. 将 `RESEARCH_DATA_DIR` 切换到新目录，保持与旧库相匹配的 Qdrant 集合、namespace、Embedding 配置。迁移工具复制检索元数据、文档和已有网页库；向量仍需使用一致快照，或在独立集合中重建。用所有者登录，核对原文件、历史报告、研究笔记和续跑回执，再开放访问。API 与 MCP 启动时发现旧 `application.sqlite` 会在打开检索库之前退出并给出迁移提示。

新版备份须暂停工作台和有写入能力的 MCP/维护进程，在同一停写窗口对 PostgreSQL 执行 `pg_dump`，保存完整检索目录（含 SQLite WAL 或一致备份、原件、解析文件、网页库）及对应 Qdrant 快照。恢复时在独立 PostgreSQL、目录和向量集合上核对 namespace、原文与任务。旧 `scripts/stage3_backup.py` 适用于旧 SQLite 布局；跨 PostgreSQL、文件系统和 Qdrant 的在线一致备份与整站灾备恢复未在本阶段演练。

## 实测

以下命令从仓库根目录执行。测试专用 DSN、临时端口和文件路径由环境注入。发布仓未读取运行仓的数据或凭据。各专项套件有重叠，不与全量计数累加。

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 依赖、Compose | `uv sync --locked`、`uv lock --check`、`docker compose --project-directory . -f deploy/compose.yaml config --quiet` | 锁文件与配置解析通过。独立运行的数据库为 postgres:16-alpine / 16.15。 |
| Python 全量 | `RESEARCH_TEST_DATABASE_URL=<独立测试DSN> STAGE2B_REPLAY=<回放文件> .venv/bin/python -m pytest -q -rs tests` | 291 项通过，0 跳过，耗时 56.92 秒。 |
| 数据库并发与迁移 | `.venv/bin/python -m pytest -q tests/api/test_postgres_store.py tests/api/test_stage3_resume.py` | 14 项通过。专用 schema 上验证同键并发提交、领取任务、事件、笔记、重试、续跑、吊销与迁移恢复，另包含离线续跑回归。 |
| 跨用户与认证 | `.venv/bin/python -m pytest -q tests/api/test_tenant_access.py` | 11 项通过。SQLite 和 PostgreSQL 两套后端分别运行同一资源矩阵。34 组方法和路径逐项比较匿名、外租户和不存在资源；双向检索经 HTTP 工具桥，在相同查询词和同向向量下只返回本租户正文。FTS5 与内存 Qdrant 的 RRF 结果均未降级。 |
| MCP、库及评测客户端 | `.venv/bin/python -m pytest -q tests/core/test_library.py tests/mcp tests/core/test_eval_external_runner.py tests/eval/test_eval_stage2b.py tests/test_langgraph_e2e_evaluation.py` | 41 项通过，含 stdio/Streamable HTTP、库授权、固定文档集合与迁移源保护。 |
| Pi | `npm ci --prefix apps/agent-runner`、`npm --prefix apps/agent-runner test`、`npm --prefix apps/agent-runner run typecheck` | 36 项通过，类型检查通过。 |
| Web | `npm ci --prefix apps/web`、`npm run build --prefix apps/web` | TypeScript 检查与 Vite 构建通过。 |
| Chromium | 见下方命令 | 13 项通过，6 项因需要另配历史评测数据或外部模型测试站而跳过。同机 Tailnet 地址连接实际 FastAPI 和 PostgreSQL 的账号测试验证了注册、刷新、退出、Demo 隔离、重新登录。其余通过项使用 Playwright 路由夹具。 |
| 入库生命周期 | `.venv/bin/python scripts/verify_stage1_lifecycle.py --port 29124` | 7/7，通过真实 PDF、BGE 和独立 Qdrant 1.20.1 检查杀进程恢复、重试、重复上传、取消、SSE 重放和原件删除。聊天模型请求为 0，临时集合已移除。 |
| 进程故障恢复 | `.venv/bin/python scripts/verify_stage3_faults.py --port 29123` | 6/6，真实 PostgreSQL 与子进程故障注入覆盖解析、网页读取、模型中断，以及报告提交前后恢复和重复请求。模型及网页响应由测试对端提供。复验时曾遇到探针读取 /proc 的瞬间子进程已退出；已将 ESRCH 与路径消失同样视为进程退出。 |

**迁移交叉验证。** 除集成测试外，使用 `git archive 5a60458 apps/api/task_store.py apps/api/__init__.py packages/research_core` 取得上版代码，由上版生成数据库、原文和已发布的 FTS5 索引，再运行上述迁移 CLI（含 `--public-demo`）。逐行比较新旧六张表的全部旧字段，结果一致。样本含 1 个会话、2 个任务、2 条消息、7 个事件、2 份研究工作和 2 个检查点。原文件字节、关键词命中、指定用户历史、原幂等键、父任务的既有续跑回执均核对通过。

**回放输入。** 本次 `STAGE2B_REPLAY` 取自 `tests/api/test_runner_switch.py -k resume_across_real_runner_processes` 的两次跨运行时试验。从产生的数据库取原请求选项、`research_work()` 与 `trace()` 组成回放文件，共校验 4 条请求、4 份笔记、33 个事件。该回放来自本次离线模型对端，历史付费评测归档未随发布仓分发。常规运行未设置此变量时，原有历史回放用例会显式跳过。

<details>
<summary>从本次离线运行生成可重复的回放输入</summary>

在仓库根目录执行以下命令，再用同一 shell 运行全量 pytest。

```sh
replay_dir=$(mktemp -d)
.venv/bin/python -m pytest -q tests/api/test_runner_switch.py \
  -k resume_across_real_runner_processes --basetemp "$replay_dir/fixtures"
export STAGE2B_REPLAY="$replay_dir/answers.json"
.venv/bin/python - "$replay_dir" <<'PYTHON'
import json
import sys
from pathlib import Path
from apps.api.task_store import TaskStore, question_options

root = Path(sys.argv[1])
cases = {}
for dbfile in sorted((root / "fixtures").glob("*/application.sqlite")):
    if dbfile.parent.is_symlink():
        continue
    store = TaskStore(dbfile.parent)
    with store.connection() as db:
        for row in db.execute("SELECT id, conversation_id, payload, status FROM tasks ORDER BY created_at"):
            task = row["id"]
            attempt = {
                "conversation_id": row["conversation_id"], "status": row["status"],
                "research_work": store.research_work(task), "trace": store.trace(task),
            }
            cases[task] = {
                "mode": "research", "payload": question_options(json.loads(row["payload"])),
                "attempts": [attempt],
            }
assert len(cases) == 4
(root / "answers.json").write_text(json.dumps({"cases": cases}))
PYTHON
```

</details>

**浏览器复现。** `PHASE1_BROWSER_URL` 指向已启动、允许创建临时账号的隔离测试站。只读历史场景另需相应历史实例和已登录账号的 Playwright storage state，可通过 `RESEARCH_TEST_STORAGE_STATE` 提供；该文件含 Cookie，应放在工作区之外。

```sh
npm run build --prefix apps/web -- --outDir "$PWD/artifacts/stage3/web-dist"
PHASE1_BROWSER_URL=http://<测试站地址和端口> STAGE3_FIXTURES=1 \
  STAGE1_BROWSER_CHANNEL=chromium npm run test:browser --prefix apps/web
```

两套故障脚本均在 `RESEARCH_TEST_DATABASE_URL` 上创建随机 schema，并在退出时清理。入库演练另外指定独立的 Qdrant URL/key、`HF_HUB_OFFLINE=1`、`RESEARCH_EMBED_MODEL_PATH` 与 `RESEARCH_RAPIDOCR_MODEL_DIR`。BGE 模型来自 Qdrant/bge-small-zh-v1.5 的固定修订 `46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59`。调用已有评测站的评测脚本使用 `RESEARCH_EVAL_SESSION_TOKEN` 和与站点相符的 `RESEARCH_EVAL_ORIGIN`。

## 适用范围

这是单应用 worker、单资料目录的部署。PostgreSQL 行锁覆盖业务并发，检索库和文件操作仍依赖本机锁与恢复流程。身份和可见性约束由应用入口执行；直接持有数据库、Qdrant 或文件系统凭据的运维主体可读取底层数据。应用未启用 PostgreSQL RLS。当前采用短连接，未进行多机扩容、吞吐或长期会话容量压测。

账号提供注册、登录、登出及当前身份。现阶段没有密码找回、账号生命周期清理、访客配额或登录限流。Cookie 按主机区分，端口不能隔离同一主机名上的不同 HTTP 服务；这些服务应处于同一信任边界或使用独立主机名。此次验收覆盖本机 Tailnet 地址，未测试第二台物理设备、公网部署或真实付费模型效果。

## 改动文件

共 61 个文件。目录左列与右列文件名拼接即为完整路径。

| 目录 | 文件 |
| --- | --- |
| `.` | `.env.example`、`README.md`、`pyproject.toml`、`uv.lock` |
| `apps/api` | `auth.py`、`business_store.py`、`report_routes.py`、`stage1.py`、`task_store.py` |
| `apps/mcp` | `__main__.py`、`config.py`、`service.py` |
| `apps/web` | `README.md`、`playwright.config.mjs` |
| `apps/web/src` | `App.tsx`、`LibrarySidebar.tsx`、`Session.tsx`、`api.ts`、`main.tsx`、`styles.css` |
| `apps/web/tests` | `auth.spec.mjs`、`report-review.spec.mjs`、`stage2a.spec.mjs`、`stage2b-live.spec.mjs`、`stage2b.spec.mjs`、`stage3-live.spec.mjs`、`stage3.spec.mjs` |
| `deploy` | `compose.yaml` |
| `docs` | `deployment.md`、`mcp.md`、`postgres-tenancy.md`、`stage-3-backup.md` |
| `packages/research_core` | `library.py`、`library_tenancy.py`、`web_research.py` |
| `scripts` | `eval_external.py`、`eval_langgraph_e2e.py`、`eval_stage1.py`、`eval_stage2a.py`、`eval_stage2b.py`、`migrate_application.py`、`stage3_backup.py`、`verify_stage1_lifecycle.py`、`verify_stage3_faults.py`、`workbench_eval.py` |
| `tests` | `conftest.py` |
| `tests/api` | `test_postgres_store.py`、`test_report_review_api.py`、`test_runner_switch.py`、`test_stage1.py`、`test_stage2a.py`、`test_stage3_deliverables.py`、`test_stage3_resume.py`、`test_tenant_access.py`、`workbench_fixtures.py` |
| `tests/core` | `test_library.py` |
| `tests/eval` | `test_eval_stage2b.py` |
| `tests/mcp` | `test_config.py`、`test_protocol.py`、`test_search_concurrency.py` |
| `tests/ops` | `test_stage3_backup.py` |
