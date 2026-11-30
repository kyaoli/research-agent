# 阶段 2 验收 · 独立 Worker、租约调度与 Redis

2026-11-30 在发布仓从 `83c35ca` 升级并验收。真实 PostgreSQL 16.15、Redis 7.4.7、Qdrant 1.20.1 和 BGE 运行在一台 Linux 主机上。API、Worker 工具桥和测试 HTTP 对端绑定本机 Tailnet IPv4。所有业务写入均落在一次性 schema、检索目录和集合中，在线工作台没有切换。

## 运行和升级

`python3 scripts/stage1.py serve` 保留单进程开发入口，也可直接运行 `.venv/bin/python -m apps.api.stage1 dev`。独立部署示例如下，每行在一个进程中运行。

```sh
.venv/bin/python -m apps.api.stage1 api --port 18111
.venv/bin/python -m apps.api.stage1 api --port 18121
.venv/bin/python -m apps.api.stage1 worker --fast-workers 2 --slow-workers 0 --ingest-workers 0
.venv/bin/python -m apps.api.stage1 worker --fast-workers 0 --slow-workers 2 --ingest-workers 0
.venv/bin/python -m apps.api.stage1 worker --fast-workers 0 --slow-workers 0 --ingest-workers 1
```

API 进程处理鉴权、派发、查询和 SSE。Worker 默认使用内核分配的 Tailnet 端口，仅提供健康检查和带任务令牌的内部工具桥。LangGraph 或 Pi 子进程直接回调领取任务的 Worker，这样阶段 1 的工具范围、模型许可、调用预算和证据账本仍由同一次执行管理。API 之间可以换实例登录、读任务和续订 SSE。

所有进程读取项目根目录的 `.env`，使用同一 PG 库、检索目录、Qdrant 集合与模型配置。Redis 的密码、地址与端口也应一致。Compose 默认把 Redis 7.4 绑定在 `${RESEARCH_BIND_HOST}:18128`，密码由 `RESEARCH_REDIS_PASSWORD` 提供，应用使用 `RESEARCH_REDIS_URL`。容器禁用 RDB/AOF，并使用 tmpfs。PG 与 Qdrant 沿用各自的持久化存储。[配置示例](../.env.example) · [Compose](../deploy/compose.yaml)

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `RESEARCH_FAST_WORKERS`、`RESEARCH_SLOW_WORKERS`、`RESEARCH_INGEST_WORKERS` | 各 1 | 每个 Worker 或 dev 进程的独立并发槽。CLI 同名车道参数优先。设为 0 会关闭该进程的对应车道。 |
| `RESEARCH_LEASE_SECONDS`、`RESEARCH_HEARTBEAT_SECONDS` | 30 秒、租期的 1/3 | 心跳间隔须大于 0 且小于租期。示例配置显式使用 30/10 秒。 |
| `RESEARCH_USER_SLOW_QUOTA` | 2 | 单个用户所有会话合计的 queued + running 慢任务上限。部署内 API 应配置相同值。 |
| `RESEARCH_PG_POOL_SIZE` | 8 | 每进程 PG 池上限，空池按需连接，取连接最多等 8 秒。规划连接数时按进程数累加并预留运维连接。 |
| `RESEARCH_RATE_AUTH`、`RESEARCH_RATE_WRITE`、`RESEARCH_RATE_QUESTION`、`RESEARCH_RATE_MCP` | 15 / 60 / 20 / 120 | 每身份每个滚动 60 秒窗口的准入数。 |

**从阶段 1 升级。** 在同一停写窗口关闭旧版进程并备份业务库、检索目录和向量集合。第一次启动在 PG 事务级 advisory lock 下将任务表升级至版本 2，创建生成列、租约字段和部分索引。后续进程读取 schema 版本后跳过建表。大任务表的首次升级会持有 DDL 锁。旧排队任务依车道继续运行，旧版遗留的 running 行没有租约，由 Worker 核对并收敛。离线 SQLite 单测适配器继续保留原重启语义。[阶段 1 迁移与备份](postgres-tenancy.md)

## 调度和故障恢复

| 车道 | 领取范围 | 验收中的隔离 |
| --- | --- | --- |
| fast | `kind=answer` 且模式为 rag 或旧记录未指定模式 | 深研模型请求挂起期间，另一进程完成了带有效文档引用的快问答。 |
| slow | agent、research | 独立执行槽。在途配额也适用于重试、重新生成和续跑创建的新尝试。 |
| ingest | 初次入库、重建 | 独立解析子进程和执行槽，不占用问答槽。 |

`tasks.lane` 从 kind 和 payload.mode 生成。Worker 在自己的车道按 `created_at,id` 排序，以 `FOR UPDATE SKIP LOCKED` 取一行。同一事务写 running、执行槽标识、数据库时钟计算的到期时间及对应进度事件。心跳用独立连接续期。行锁可能等到租约失效，续租与执行者写入均在拿到行锁后再按 PG 时钟判定。读会话、重放事件等多语句读取仍使用一致的只读快照。

每个 Worker 都有维护协程，间隔为心跳与 2 秒的较小者，可以回收别的车道。过期的问答尝试记为 `interrupted`，保留已提交的笔记和检查点。用户可以显式重试或在符合条件时续跑。入库按原 attempt ID 核对 Library 已发布的 generation。已发布则将任务补记为成功，未发布则撤销 pending generation。记录已结束的尝试也能挡住晚启动的旧解析器。消息、任务结果和终态事件在同一 PG 事务内发布，每个任务与消息角色有唯一约束。提交回执丢失时按落库的结果处理。

`.workbench.lock` 由在线进程共享，保留旧离线工具的排他锁语义。短暂的跨存储操作，如删除文档与取消任务、检查引用与提交结果，由检索目录中的 `.mutation.lock` 协调。模型推理和常规检索在锁外运行。连接池耗尽或暂时断连时，调度和回收按 0.5 至 8 秒退避。无法确认续期时停止执行。业务库是必要依赖，Redis 故障不影响租约及在途配额。

## Redis 协议与降级

| 功能 | 键或通道 | 权限、有效期和失败行为 |
| --- | --- | --- |
| 检索/重排 | `ra:v2:cache:<namespace>:search:<kb_id>:<generation>:<params_hash>` | 先检查请求者和允许文档，再取活动代次。一个代次直接入键，多个代次排序取摘要。参数覆盖库所有者和请求者、查询、limit、Qdrant 地址/集合/阈值、Embedding 与重排器实现/模型/路径、重排深度等。TTL 300 秒，只缓存成功非降级结果的有序证据 ID、分数和 truncated。命中后仍从库中核对活动文档和代次并读取正文。替换代次会自然使用新键。 |
| 网页抓取 | `ra:v2:cache:<namespace>:web:<scope_hash>` | 先校验任务候选或明确授权的 URL、域名和日期，再以请求者、规范 URL、域名/日期限制与 provider 身份摘要取缓存。TTL 120 秒，复用正文、标题与真实抓取时间。每次读取仍生成属于该任务的 read/evidence ID。 |
| 并发回源 | 数据键加 `:lock` | Lua 原子读取结果或用随机令牌 `SET NX PX` 取得 30 秒锁。等待者以 50 ms 间隔读取，网页还受任务 deadline 约束。写回与删锁用 Lua 比对令牌，过期的执行者不能覆盖新值。连接/读超时各 150 ms，错误后约 1 秒再次探测。故障期间直接检索或抓取。 |
| 速率配额 | `ra:v2:rate:<namespace>:<group>:<sha256(identity)>` | Lua 以 Redis TIME 产生毫秒分数，ZSET 用随机成员区分同毫秒请求。一次执行完成修剪、计数、准入及 60 秒 TTL。超限返回 HTTP 429 和 Retry-After。认证组按直接连接的来源 IP，普通写、提问和 MCP 按用户 ID。Redis 故障时改用每进程滚动窗口，最多保留 4096 个最近使用的身份桶。 |
| SSE 唤醒 | `ra:v2:events:<namespace>` | 写事务收集涉及的 task_id，提交成功并归还 PG 连接后，每个任务发布一次 ID。同一 API 的 SSE 连接共享一个 Redis 订阅。通知只唤醒对应任务的本地等待者，订阅确认、断开和重新订阅均会唤醒读者。 |

普通写覆盖库/会话创建、上传、重建、删除、取消等。提问组也覆盖问答类重试、续跑和报告重新生成。资源操作先检查用户、所有权或公共库写权限，再扣相应额度。认证组在密码哈希之前限流。MCP HTTP 在 Host、Origin、Bearer 检查后限制已认证的 POST，包含初始化。stdio 通过协议返回结构化限流错误。另在 PG 创建慢任务的事务内对用户取得 advisory lock，核对其在途行数，满额返回 429。该配额在 Redis 停机时仍全局生效。[MCP 入口](mcp.md)

**SSE 的顺序由 PostgreSQL 决定。** 服务先登记等待者，每轮清除唤醒标记再按 `seq > cursor` 拉取，逐条推进游标。每批至多 100 条，满批直接继续。正常空闲连接在收到通知时读取，最长 5 秒额外查一次，覆盖 PG 已提交而进程未能发出 PUBLISH 的窗口。Redis 离线期间改为每 250 ms 查一次，连接自动重新订阅。客户端带最后处理的 Last-Event-ID 或 after 即可重连，两者同时传时沿用 after 优先。发事件和空闲心跳前继续复查用户会话。

## 复验命令

在本仓根目录运行，使用 Linux、Docker、Tailscale、Python 3.12 和本地 Node/Chromium。全量回归需预先安装 Web 与 Pi 的 npm 依赖和 Playwright Chromium。集成环境变量放入本仓的私有 `.env` 或导出到启动进程。所需测试资源如下。

- `RESEARCH_TEST_DATABASE_URL` 指向独立 PostgreSQL 16 库。用例会建立、删除各自的随机 schema。
- `RESEARCH_TEST_REDIS_URL` 指向独立 Redis 7，供缓存、限流和浏览器测试使用。集群故障脚本自行启动并停启另一只随机命名的 Redis 7.4 容器。
- `RESEARCH_TEST_QDRANT_URL`、`RESEARCH_TEST_QDRANT_API_KEY` 指向隔离 Qdrant。原有入库演练读取 `RESEARCH_QDRANT_URL`、`RESEARCH_QDRANT_API_KEY`，把这两项也设为相同的隔离值。
- `RESEARCH_EMBED_MODEL_PATH` 和 `RESEARCH_RAPIDOCR_MODEL_DIR` 指向测试用 BGE、RapidOCR 权重。实测使用本地权重副本和 `HF_HUB_OFFLINE=1`。
- 为启用 Python 历史契约回放，设置 `STAGE2B_REPLAY` 为 answers.json。实测复用上阶段离线生成的 4 条请求、4 份笔记、33 条事件。生成该输入的完整命令见[阶段 1 的回放输入](postgres-tenancy.md#实测)。

```sh
uv sync --locked
uv lock --check
docker compose --project-directory . --env-file .env -f deploy/compose.yaml config --quiet

.venv/bin/python -m pytest -q -rs tests
.venv/bin/python -m pytest -q tests/api/test_worker_leases.py tests/api/test_rate_limit.py tests/core/test_shared_cache.py

npm --prefix apps/agent-runner test
npm --prefix apps/agent-runner run typecheck
npm run build --prefix apps/web
.venv/bin/python scripts/verify_workbench_browser.py

.venv/bin/python scripts/verify_stage2_cluster.py
.venv/bin/python scripts/verify_stage1_lifecycle.py --port 29341
.venv/bin/python scripts/verify_stage3_faults.py --port 29343
```

集群脚本在同一份随机业务 schema 上启动两个 `api --port <port>` 和三个 `worker`，用 CLI 将每个 Worker 限定为一条车道。它检查独立 PID、两个 Redis 订阅者、Worker 桥不提供用户任务 API，然后从 API-1 提交、从 API-2 读 SSE。期间执行 Docker stop/start 和对慢 Worker 的 SIGKILL。浏览器脚本从仓库的 Word/PDF 和 b04/b05 合成材料生成已保存的会话，运行全部既有浏览器用例。模型和网页 HTTP 对端受控，实际入库、工具调用、报告校验、持久化及下载均走应用路径。两个新脚本均自动清理自己的进程、schema、集合和临时目录。[集群演练脚本](../scripts/verify_stage2_cluster.py) · [浏览器验收脚本](../scripts/verify_workbench_browser.py)

## 实测结果

表中延迟为同机一次完整演练的墙钟观测。SSE 延迟从发起跨实例取消到消费完最后一个事件。测试组有重叠，不累加计数。

| 检查 | 实测 |
| --- | --- |
| 真实双 API 与三个独立 Worker | API PID 1887446、1887681。slow 1888363、fast 1888451、ingest 1888620。3 秒租约、0.5 秒心跳。深研阻塞在模型对端时，其租约到期时间向后移动 **3019 ms**，同一用户的快问答 **2653 ms** 完成，返回有效引用。 |
| SIGKILL 与发布一致性 | 强杀正在执行深研的慢 Worker，**3062 ms** 后由存活 Worker 自动恢复为 interrupted，结果为空，产生 **1** 条中断事件、**0** 条助手消息。已完成的报告在原有故障演练中只发布一次。 |
| SSE 实时、断线与漏通知 | 正常通知 **10 ms**。丢弃一次提交后的 PUBLISH，**4682 ms** 后从 PG 补齐。三组真实 RAG 均收到 **8** 个顺序事件。取消用例的前缀与 Last-Event-ID 后缀逐项等于完整流，序号为 1、2、3。再用 after 和末尾游标验证尾段与空结果。 |
| Redis 停机并原地恢复 | 保持 SSE 已连接后停 Redis，跨实例取消 **91 ms** 到达。带引用问答 **2498 ms** 完成。每实例窗口设置 4，同用户连续得到 202 × 4、429 × 1。恢复 Redis 后两 API 自动重新订阅，SSE **9 ms**、问答 **2329 ms**，新共享检索键和限流键均已生成。网页适配器在健康、故障、恢复三个阶段各回源 1 次，同阶段健康缓存的第二次读取命中。 |
| 公平与洪峰 | 12 个同用户请求分散到两 API，4 个 202、8 个 429，另一用户同时段收到 202。独立 Lua 测试中 64 次并发争用 5 个名额，恰有 5 个通过。PG 专项中，同用户 8 个会话争用 2 个慢配额，2 个入队。另一用户的慢任务及原用户的快任务均可提交。 |
| 代次、租户和 singleflight | 两个 Library 实例、8 个同时查询，Embedding/重排各执行 1 次，切代后各累计 2 次且证据 ID 改变。外租户访问已预热私库仍被拒绝，公共库的不同请求者各自占用独立缓存。6 次并发网页读取仅 1 次回源，6 个任务具有独立证据 ID。切换用户或范围后分别回源。 |
| Python、Pi、Web | Python 311 项通过、0 跳过，耗时 73.96 秒。阶段 2 的三份专项用例合计 20 项，单独运行耗时 15.89 秒。Pi 36 项通过、0 跳过，TypeScript 检查和 Vite 构建通过。Chromium 单次运行 19 项全部通过，耗时 1.4 分钟，含跨用户鉴权、真实上传、取消、恢复、窄屏引用和下载。 |
| 既有入库/故障脚本 | 入库生命周期 7/7，真实 PDF/BGE/Qdrant，模型请求 0。研究故障演练 6/6，覆盖解析子进程、抓取和模型中断、发布前回滚、发布后唯一结果与续跑快照复用（上游请求合计 2 次）。 |
| 兼容升级与连接池 | 以 `git archive 83c35ca apps/api` 的旧代码产生 3 个任务、2 条消息、4 条事件。新版首次打开后逐值核对任务 16 个旧字段、全部消息及事件。两条排队任务保留，旧 running 行只收敛一次。另测池大小 1 时占满连接、释放、重新领取，以及终态事务提交前/后丢失回执。 |

<details>
<summary>复验 83c35ca 的 PostgreSQL 原地升级</summary>

在仓库根目录导出隔离测试 DSN 后，运行下列命令。旧版本在子进程内建库。随后新版在同一个 schema 上执行升级。

```sh
old_src=$(mktemp -d)
git archive 83c35ca apps/api | tar -xC "$old_src"
.venv/bin/python - "$old_src" <<'PYTHON'
import os, subprocess, sys
from contextlib import closing
import psycopg
from apps.api.task_store import TaskStore
from apps.api.worker import CANCELLED, EXPIRED
from scripts.workbench_eval import isolated_postgres

legacy = """
import os
from apps.api.task_store import TaskStore
s = TaskStore.postgres(os.environ['UPGRADE_DSN'])
c = s.create_conversation('kb')['id']
s.enqueue_question(c, 'running', [], request_key='r', options={'mode':'agent'})
s.claim('answer')
s.enqueue_question(c, 'queued', [], request_key='q')
s.enqueue_ingest('kb', 'doc', reindex=False)
"""
with isolated_postgres(os.environ['RESEARCH_TEST_DATABASE_URL']) as dsn:
    subprocess.run([sys.executable, '-c', legacy], cwd=sys.argv[1], check=True,
                   env={**os.environ, 'PYTHONPATH': sys.argv[1], 'UPGRADE_DSN': dsn})
    with psycopg.connect(dsn, autocommit=True) as db:
        cols = [r[0] for r in db.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid='tasks'::regclass "
            "AND attnum>0 AND NOT attisdropped ORDER BY attnum")]
        def snapshot():
            return [db.execute(q).fetchall() for q in (
                'SELECT '+','.join(cols)+' FROM tasks ORDER BY id',
                'SELECT * FROM messages ORDER BY id', 'SELECT * FROM run_events ORDER BY task_id, seq')]
        before = snapshot()
        with closing(TaskStore.postgres(dsn)) as store:
            assert snapshot() == before and list(map(len, before)) == [3, 2, 4]
            assert db.execute('SELECT lane,status FROM tasks ORDER BY lane').fetchall() == [
                ('fast','queued'), ('ingest','queued'), ('slow','running')]
            assert store.recover_one(None, EXPIRED, CANCELLED)
            assert not store.recover_one(None, EXPIRED, CANCELLED)
            assert db.execute("SELECT count(*) FROM tasks WHERE status='interrupted'").fetchone() == (1,)
PYTHON
rm -r "$old_src"
```

</details>

另一次空目录同时冷启动了 3 个 API 与 3 个 Worker，6 个健康检查全部通过。收尾时核对隔离 PG 中剩余测试 schema 为 0，隔离 Qdrant 中剩余集合为 0。随后删除了本轮临时容器、权重副本和测试数据目录。

## 适用边界

- 本阶段支持共享同一份本机检索文件的多进程。SQLite WAL、原件与文件锁仍依赖共享本地文件系统。跨主机分片、网络文件系统、跨库在线一致备份未验收。
- 车道隔离的是执行槽。CPU、内存、PG、向量库和上游模型吞吐仍共享。并发按各进程配置之和计算。每用户配额限制占用量，车道内部仍按 FIFO 领取。单次演练不提供长期吞吐或 P95/P99 保证。
- 业务内终态具有唯一性。已经送到外部供应商的请求可能已执行或计费，强杀后不会盲目重发。任务可保存的进度取决于已提交的检查点。上传文件与派发之间的中断仍沿用阶段 1 的重复上传恢复路径。
- Redis 故障期间失去跨进程缓存合并与全局频率协调。本地窗口按进程独立计数，恢复后不补账。同 IP 的注册/登录共享窗口。若回源超过短锁期限，可能有额外回源，旧持有者无法写回覆盖新结果。网页缓存有 120 秒新鲜度窗口。变更同路径下的模型权重应配合模型/索引版本切换。
- SSE 的零遗漏、零重复以客户端提交最后已处理的 PG 游标为前提。Redis 健康时也会做低频补读，覆盖通知与事务间的故障窗口。PG、检索目录、模型或 Qdrant 本身的高可用切换未在此阶段部署。

## 改动文件

共 35 个文件。

| 目录 | 文件 |
| --- | --- |
| `.` | `.env.example`、`README.md`、`pyproject.toml`、`uv.lock` |
| `apps` | `rate_limit.py` |
| `apps/api` | `agent_tools.py`、`auth.py`、`business_store.py`、`event_notifications.py`、`mutation_lock.py`、`report_routes.py`、`stage1.py`、`task_store.py`、`worker.py` |
| `apps/mcp` | `config.py`、`server.py`、`service.py` |
| `deploy` | `compose.yaml` |
| `docs` | `deployment.md`、`mcp.md`、`stage2-workers-redis.md` |
| `packages/research_core` | `library.py`、`shared_cache.py`、`web_provider.py`、`web_research.py` |
| `scripts` | `migrate_application.py`、`verify_stage1_lifecycle.py`、`verify_stage2_cluster.py`、`verify_stage3_faults.py`、`verify_workbench_browser.py` |
| `tests` | `conftest.py` |
| `tests/api` | `test_rate_limit.py`、`test_worker_leases.py` |
| `tests/core` | `test_shared_cache.py` |
| `tests/mcp` | `test_search_concurrency.py` |
