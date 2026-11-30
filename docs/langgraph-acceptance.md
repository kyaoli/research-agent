# Python LangGraph 运行时验收

2026-11-24，同一台 CPU 工作台，同一份根目录配置。Pi 与 LangGraph 同题对照固定使用 `deepseek-flash`；另外用 `gpt-6-luna` 复测 Docker 原题及同一份历史坏稿。每个外部题都从 FastAPI 上传原帖、创建会话、提交研究问题，然后从任务、研究工作区、用量、轨迹和证据接口采集结果。模型、网页供应商、检索及 SQLite 都实际运行。Pi、LangGraph 和额外的 CPA 对照分别使用独立资料目录、集合与 Tailscale 端口（18124、18125、18126）。实验结束后已关闭三个临时服务。完整响应在本机 `artifacts/langgraph-acceptance/`。

## 同日外部题对照

题目和上传文件沿用 [Docker 原帖及官方入口](../evaluation/external/community/holdout/cases.json) 和 [PostgreSQL 原帖及官方入口](../evaluation/external/community/diagnostic/cases.json)。两题此前已用过，属于已知故障回归。模型/工具上限均为 16/24，时限 600 秒。引用数按报告中不同的标签计，token 取供应商报告的总数，秒数取成功任务的 worker 用时（不含排队）。

| 外部题 / 模型 | Runner | 模型请求 | 工具（网页抓取） | 本地 / 网页引用 | 供应商总 token | 用时 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Docker / DeepSeek | Pi | 13 | 24（13） | 8 / 0 | 101,648 | 25.31 秒 |
| Docker / DeepSeek | LangGraph 复测 | 6 | 9（3） | 0 / 0 | 32,131 | 13.44 秒 |
| Docker / gpt-6-luna | LangGraph | 6 | 5（3） | 0 / 0 | 12,982 | 15.87 秒 |
| PostgreSQL / DeepSeek | Pi | 15 | 17（3） | 3 / 10 | 140,959 | 40.41 秒 |
| PostgreSQL / DeepSeek | LangGraph 初轮 | 14 | 21（5） | 0 / 0 | 148,199 | 42.70 秒 |
| PostgreSQL / DeepSeek | LangGraph 调整后 | 11 | 15（2） | 2 / 8 | 102,503 | 32.15 秒 |

两道题的成功任务都发布了 partial。Docker / LangGraph / DeepSeek 首轮遭遇网络失败，同样计入回归记录。它有 2 次模型开始事件、2 次本地工具，只有首次模型响应报告了用量（1,734 tokens）。第二次遇到 TCP 建连超时，任务返回 `MODEL_TRANSPORT_FAILED`，尚未进入网页抓取。成功复测使用新会话及新回执。两题连同 gpt-6-luna 对照共 7 次外部提交，6 次终态 succeeded、1 次 failed。

**Docker。** 历史两版各抓 15 次、各用尽 24 个工具额度。本次同日 Pi 的 13 次抓取包含 12 次 `NO_CONTENT` 和 1 次范围拒绝。它引用了原帖条件，仍缺官方依据。新图的两个模型都在第三次 `docs.docker.com` 抓取失败时走 `same_origin_failures → final_round`。DeepSeek 当时全局连续失败数只有 2，同源计数仍准确触发。和同日同模型 Pi 相比，工具少用 15 次（62.5%），模型少请求 7 次，官方证据仍为零。两份新图终稿均明确缺证。抓取供应商可以把 404 映射为 `NO_CONTENT`，本次统计的是实际工具错误码，无法从它反推 Docker 官网的 HTTP 状态。[历史报告](external-evaluation.md) · [供应商映射](../packages/research_core/web_provider.py)

**PostgreSQL。** 首次图运行拿到了官方原文；初核报 2 项、修复 1 次后仍有 1 项，发布了零引用的通用缺证模板。这个结果促成了定向修复失败后的数字段落处理。调整后的新任务同样只修复 1 次，第二次核验仍有 1 个数字段不合格。图剔除该段后交付 10 个引用。对实际发布稿重放逐段数字核对，缺数字项为零。逐条查询证据接口，10/10 均属授权范围、已交付模型且快照、定位和摘录吻合。正文依据 [E28] 解释 MVCC 保留旧行版本，依据 [E10] 解释普通 VACUUM 复用空间与尾页例外，依据 [E21][E13] 区分关系大小、TOAST 和索引。关于 pageinspect 的延伸建议缺直接出处。Pi 的 13/13 个引文也能还原到交付快照。[外部评分点](../evaluation/external/community/diagnostic/gold.json)

可在本机查阅 [同日回执与完整轨迹](../artifacts/langgraph-acceptance/runs/)。Pi / 初版图 / 调整后图在 `pi` / `langgraph` / `langgraph-final` 各有独立标签，额外模型为 `langgraph-cpa`。供应商状态、模型采样和网页内容会变化。每题每组各次运行均单列，难以据此估计长期节省比例。

## 业务断点与历史回读

在独立端口 18124 用 Pi 运行 PostgreSQL 原题，等真实笔记和原文落盘后经 API 取消。旧 SQLite Checkpoint 留下 3 条笔记、2 段原文。停 Pi 后以同一目录、同一集合和新 runner 启动 API，使用 `POST /api/tasks/{id}/resume` 恢复。首轮 LangGraph 的 `model.started.checkpoint_evidence_ids` 与这两个旧 ID 完全一致，原任务的工作区、轨迹哈希均未改变。该子任务取证后第 10 次模型调用遭遇 TCP 建连超时，失败的子任务仍有可恢复的 3 条笔记、24 段原文。

再次从上述 24 段原文的子任务断点经 API 续跑。新尝试 3 次模型请求、1 次工具操作，修复调用连接失败，图选用已去除数值问题段的草稿，成功发布 partial 报告，保留 11 个引文，其中含最初 Pi 交付的两段原文。对发布稿再次核对，缺数字项为零。[首次恢复轨迹](../artifacts/langgraph-acceptance/cross-resume.json) · [再次续跑的回执](../artifacts/langgraph-acceptance/cross-resume-retry.json)

另从切换前已完成的两个 Pi 任务再读报告、工作区和全部轨迹（65 和 75 个事件）。三项分别对规范化 JSON 做 SHA-256，两个任务的切换前后摘要均逐项相同。[本机回读记录](../artifacts/langgraph-acceptance/history-check.json)

固定文档问答和普通 Agent 也从 18125 的正常上传、提问接口运行。两者均回答上限为 128 并引用 [E1]，模型/工具次数分别为 1/0 和 2/2。只读浏览器检查了旧 Pi、新 LangGraph 的 PostgreSQL 报告及 Markdown、PDF、Word 导出入口。

## 真实历史坏稿的单次修复

使用 b08 在 stage2b-release 实际发布的整篇坏稿、原笔记及报告引用的六段原文。初稿原样重放，图恢复证据与笔记后自行核验、选择修复路径，并把问题和原文交给真实模型。实验把模型许可替换为仅接受指定许可路径的内存 HTTP 应答。修复调用走正式 LangGraph 图和流式供应商客户端。下表是 runner 级实验；FastAPI 发布路径另由外部题覆盖。[冻结输入](../evaluation/runtime/b08-repair.json) · [脚本](../scripts/eval_langgraph_repair.py)

| 修复模型 | 真实模型请求 | 修复前段内找不到的数字 | 修复后 | 模型用时 | 供应商总 token |
| --- | ---: | --- | --- | ---: | ---: |
| deepseek-flash | 1 | 1128、129 | 0 项 | 3.58 秒 | 4,622 |
| gpt-6-luna | 1 | 1128、129 | 0 项 | 15.95 秒 | 4,570 |

调整前两模型也分别单次修复通过（4,399、4,361 tokens），表中数据为调整后的复测。两次复测均经过 `verify_report(2) → repair_report(1次) → verify_report(0)`，复核后的报告有引用，给出有依据的 128 字符上限，保留 partial 状态。1128 是抄写错误。129 是原稿作为超限例子推导出的数字，原引用没有逐字出现，不能据此判为事实错误。逐段数字比对能发现漂移，也会提示这类合理推导。修复成本包含一次真实模型调用，重放首稿不计入供应商用量。单题两模型各一次，没有估算线上自然触发率。

在项目根目录执行以下命令可分别复验这两次打回。每次选择新的输出路径，保留所有尝试。

```sh
RESEARCH_MODEL_PROVIDER=deepseek RESEARCH_MODEL=deepseek-flash \
  .venv/bin/python scripts/eval_langgraph_repair.py --execute --output artifacts/recheck/b08-deepseek.json

RESEARCH_MODEL_PROVIDER=cpa RESEARCH_MODEL=gpt-6-luna \
  .venv/bin/python scripts/eval_langgraph_repair.py --execute --output artifacts/recheck/b08-cpa.json
```

外部题按[提交器的复现步骤](../evaluation/external/README.md)运行。两组服务启动时分别设置 `RESEARCH_RUNNER=pi` 与 `RESEARCH_RUNNER=langgraph`，另设独立的 `RESEARCH_DATA_DIR`、`RESEARCH_QDRANT_COLLECTION`、`RESEARCH_APP_PORT`。在诊断、预留清单上分别选择 `community-so-62509238` 和 `community-so-25943274`。使用新的 run label，保留仍在采集的回执。同日网络与供应商响应可能不同，重跑不会强制产生 404。
