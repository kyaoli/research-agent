# 多用户在线架构（阶段 1–3）

一次提问有两个回执。API 在 PostgreSQL 提交排队事务后返回 HTTP 202 和 task_id；Worker 提交终态后，客户端从 SSE 得到带序号的完成事件，再读带引用的答案。两次提交之间可以断开浏览器、切换 API 实例或更换执行者。HTTP 延迟、排队时间和用户看到答案的时间分别测量。

```mermaid
flowchart LR
    U[浏览器 / 程序客户端] -->|Cookie 或 Bearer| A[工作台 API]
    A -->|账号、任务、事件游标| PG[(PostgreSQL)]
    W[fast / slow / ingest Worker] <-->|领取、续租、终态事务| PG
    W -->|执行 / 任务限定工具桥| R[LangGraph 或 Pi 子进程]
    A <-->|限流 / SSE 唤醒| RD[(Redis)]
    W -->|缓存 / 提交后通知| RD
    W --> L[Library / WebResearch]
    M[授权 MCP 客户端] -->|Streamable HTTP| S[MCP 服务]
    S --> L
    L --> F[(原件、活动代次、SQLite FTS5、网页快照)]
    L --> Q[(Qdrant)]
    L --> RD
    P[Prometheus] -->|各进程 /metrics| A & W & S
```

## 身份、范围和存储

注册和登录使用带独立盐的 scrypt，客户端持有随机会话凭据，PG 保存摘要与七天有效期。工作台使用 HttpOnly、SameSite=Strict、Path=/api 的 Cookie，也接受同一会话的 Bearer。读取任务、回执、事件、报告和网页证据时，先核对登录者和资源所有者。未登录返回 401，他人私有资源与不存在的资源均返回 404，写公共示例库返回 403。共享示例文档的用户仍各自拥有会话、提问和答案。服务在应用层执行授权，底层存储账户属于受信运维边界。[租户模型与迁移](postgres-tenancy.md)

| 所在层 | 持有的状态与一致性 |
| --- | --- |
| PostgreSQL | 用户、会话摘要、任务和租约、消息、顺序事件、研究笔记与检查点。会话内的幂等键可找回同一任务。同键不同请求返回 409。终态、助手消息和最终事件在同一事务提交。 |
| 检索目录 | 原件、解析缓存、活动 generation、文档元数据、证据和 FTS5 索引存于本地文件和 SQLite；网页读取记录与快照存于网页库。业务库通过 namespace 绑定检索目录。 |
| Qdrant | 向量检索限定活动代次，再与词法候选做 RRF 融合。开启重排时以 CPU Cross-Encoder 重排候选头部，并复查仍可用的证据。向量服务出错时可以返回带 degraded 标记的词法结果。 |
| Redis | 带 TTL 的派生缓存、并发回源锁、滚动限流窗口、SSE 唤醒通道。用户身份、权属、任务进度、网页证据和最终答案均可从相应的持久存储核实。 |
| 执行进程 | 工作台和 MCP 独立运行。Worker 为模型子进程签发任务专用工具令牌，冻结允许查阅的来源。MCP 绑定配置的用户、文档和网页授权，HTTP 使用独立实例 Bearer；stdio 使用进程配置。[MCP 部署](mcp.md) |

## 从派发到重放

1. API 校验 Host、写请求来源及大小，解析会话，再验证库和文档权限。新的慢任务在 PG 内按用户加事务锁检查排队与运行配额；Redis 的提问限流独立生效。
2. fast 处理固定问答，slow 处理 agent/research，ingest 处理上传与重建。每个进程可分别指定槽数。每个槽在自己的车道按创建时间和 ID 用 `FOR UPDATE SKIP LOCKED` 领取一行，提交租约和首个执行事件，再进入实际工作。
3. Worker 续租及写操作按 PG 时钟检验租约。失租时旧执行者停止，维护协程回收。问答可保留检查点供显式重试或续跑；入库先核对该尝试的代次是否已发布，再决定终态。检索和模型推理在跨进程修改锁之外，短暂的跨存储操作仍在共享目录上互斥。
4. 事务成功后才发 Redis 通知。API 的 SSE 先登记等待者，再按 `seq > cursor` 从 PG 读取。读者在有事件或发心跳前复核会话；一批最多 100 条。订阅正常时最长 5 秒补查，失联时约 250 ms 补查。客户端通过 Last-Event-ID 或 after 续读。通知可丢失，已提交事件仍能按序读回。[调度及故障实测](stage2-workers-redis.md)

## 缓存及限流口径

检索缓存先验权，再按请求者、库、活动代次、查询、允许文档、模型和排序参数分键。缓存有序证据引用和分数，TTL 300 秒；命中后再从活动代次取内容。网页缓存以请求者、URL、来源范围、时间范围和 provider 身份分键，TTL 120 秒。复用快照时为当前任务写入专属证据。Redis Lua 原子取得缓存或 30 秒锁；新发布、释放都核对锁令牌。等待者每 50 ms 检查。降级结果不进入检索缓存。Redis 不可用时可以直接回源。

速率窗口使用 Redis TIME 和 ZSET，每次检查原子修剪过期成员并准入或拒绝。认证组以直连来源 IP 为单位；写入、提问和 MCP 以已授权用户为单位。拒绝带 Retry-After。Redis 失联时回落到各进程最多 4096 个身份桶，本地窗口的准入数可以随实例数增加；PG 慢任务在途配额仍然跨实例。[完整 Redis 键和 TTL](stage2-workers-redis.md)

## 指标、日志与排障

每个服务进程使用标准 prometheus-client 注册表。API 与 Worker 的 `GET /metrics` 和 `/health` 共用 RequestBoundary，在正确的 Tailnet Host 下可免工作台登录读取。Worker 的内部工具仍需任务凭据。MCP 的 `/metrics` 与 `/mcp` 均经过 Host、Origin、实例 Bearer 校验。拒绝访问同样产生 HTTP 指标。没有用户、任务、会话、查询、地址或模型原文标签。

| 序列（省略公共前缀 `research_`） | 标签与读法 |
| --- | --- |
| `http_requests_total`、`http_request_seconds` | route 为注册模板或 unmatched，method 为标准方法或 OTHER，status 为响应状态码。计至应用返回，包含 SSE 流开放时间。抓取请求本身也进入后续快照。协议解析错误及 Uvicorn 在进入 ASGI 前的过载拒绝属于服务端接入层。 |
| `task_queue_wait_seconds`、`task_duration_seconds` | 前者按 lane 统计实际领取，后者按 lane、mode、终态 status 统计任务创建至终态事件。后者的 `_count` 即该状态完成数，排队取消的任务可有终态但没有领取样本。无法重构时间的历史记录会跳过耗时样本。 |
| `tasks`、`queue_scrape_success`、`lease_recoveries_total` | Gauge 现场读取各车道 queued/running。多个进程看到同一 PG 队列，对同一部署按 lane/status 取 max；连接失败时查看 scrape_success。租约回收计数随负责回收的进程增长。 |
| `hybrid_search_seconds`、`rerank_seconds`、`qdrant_degradations_total`、`web_fetch_seconds` | 真实混合回源总时长包含重排子区间；重排单独计时。向量查询故障单列。网页按固定状态统计真实 provider 抓取。热缓存命中不进入回源耗时。 |
| `graph_circuit_breaks_total`、`model_tokens_total` | Worker 从提交的 graph.decision 与 model.completed 事件计数。只统计对端报告的 token，total 与 input/output 等 kind 有重叠。 |
| `cache_events_total`、`rate_limit_total` | 检索和网页缓存分别记录 hit、miss、wait、degraded。一次等待之后仍可命中；命中率分母用 hit + miss。限流按 group、outcome、backend 计数，PG 慢任务配额产生的 429 另体现在 HTTP 状态中。 |
| `sse_connections`、`sse_reads_total` | 当前 SSE 等待者数量，及按 initial/notification/poll/drain/reconnect 分类的 PG 游标读取次数。多个事件可合并一次唤醒。 |
| `pg_pool_connections` | 每进程的 size、available、in_use、max、waiting，waiting 计等待取连接的请求数。in_use 取 size 减 available，含正在建立的连接。 |

例如，跨 Worker 查 fast 车道排队 P95，可用 `histogram_quantile(0.95, sum by (le) (rate(research_task_queue_wait_seconds_bucket{lane="fast"}[5m])))`。同一进程重启会重置计数；多实例应先对各实例计算 rate 再求和。直方图按桶内插值，低样本量下应同时检查桶边界及样本数。任务指标记录在本地事务提交之后，进程恰在提交与记录之间退出会漏计，审计任务总数时以持久化记录为准。

客户端可传单个 UUID 格式的 X-Request-ID，缺失或不合规时服务生成，响应头回传。API 将关联 ID 持久化到新任务，旧任务空值以 task_id 回退。Worker 领取后绑定当前执行上下文，授权的内部工具也能接回提交上下文。一次定位可先按响应头查 `http.completed` 和 `rate.decision`，从 `task.dispatched` 找到 task_id，再查 `task.claimed`、`cache.lookup`、回源时的 `retrieval.completed` 或 `web.fetch`、最后的 `task.terminal`。工作台使用固定字段的 JSON 记录，任务和 Worker 标识保留在日志内。HTTP 日志只保存模板和状态等元数据。应用业务数据中的问题、报告和研究轨迹需要按原有权限读取。

## 部署与升级边界

在仓库根目录配置私有 `.env`，执行 `uv sync --locked`。同一部署共用 PG、检索目录、Qdrant 集合和 Redis namespace。分别启动 `python -m apps.api.stage1 api` 与 `worker`，用 `--fast-workers`、`--slow-workers`、`--ingest-workers` 配置槽。需要长期抓取的 Worker 用 `--port` 固定其 Tailnet 端口。Prometheus 将每个 API/Worker 端口列为独立 target，MCP target 另配 Bearer 凭据；同一个端口有单一进程注册表。stdio MCP 无 HTTP listener。PG 连接预算按所有进程池上限累加，另预留迁移和运维连接。访问授权和采集网络均应落在相同信任边界内。

例如，API 使用 18111、独立 Worker 显式指定 `--port 18131`、MCP 选择 Streamable HTTP 并使用 18127 时，可以在采集端配置如下。将占位地址替换为实际 Tailnet IPv4，凭据文件放在采集端且只允许采集进程读取。

```yaml
scrape_configs:
  - job_name: research-workbench
    static_configs:
      - targets: ["<tailnet-ip>:18111"]
        labels: {role: api}
      - targets: ["<tailnet-ip>:18131"]
        labels: {role: worker}
  - job_name: research-mcp
    authorization:
      type: Bearer
      credentials_file: /run/secrets/research-mcp-token
    static_configs:
      - targets: ["<tailnet-ip>:18127"]
```

从阶段 2 升级时停旧进程并备份 PG、检索目录与相应向量集合。新进程在 PG advisory lock 下将业务 schema 2 升至 3，增加可空的 request_id，既有任务可继续领取。v2 程序再次启动时只接受其已知 schema 版本，回退需要相配的备份与程序。当前共享文件锁、文件原件、SQLite 元数据和代次发布流程限定了同机多进程部署。本阶段没有验证多机共享盘、跨机时钟偏差、公网 TLS 反代、灾备切换或长期容量。[部署记录](deployment.md) · [可复现实测与限制](load-test-report.md)
