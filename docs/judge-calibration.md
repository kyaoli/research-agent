# 外部报告的 LLM Judge 校准

本次在 2026-11-25 对 14 道真实外部原题的 28 份冻结报告评分。每份报告分别提交给 CPA 的 `gpt-6.2-sol` 和直连 DeepSeek 的 `deepseek-flash`，每个模型各完成一轮。对照使用原有盲评 `results.json`。原盲评由 Codex 子代理阅卷并由主代理复核分歧。QASPER 原作答由人类标注，原报告的整题评级未经过独立人工终审。[外部评测及原始评分](external-evaluation.md) · [冻结结果](../evaluation/external/results.json)

## 评分材料与规则

- 每次请求只含原题、金标条件、单份匿名正文和实际引用摘录，摘录只保留正文对应的标签与文字。社区题要求覆盖预登记的必要要点。QASPER 的不同原始作答按完整备选解释，语义相同的文本无需逐字对齐。同一轮没有把两份报告放进一个上下文，模型也没有收到版本、文件路径、历史分数、来源核验状态或另一份报告。报告内原有的术语和引用标记保留。
- `answer` 分 `full`、`partial`、`incorrect`。必要条件齐全且无实质错误才给 `full`。泛化的缺证模板计 `incorrect`，贴题的不可答结论可以得分，例如原论文没有量化注意力机制本身的增益时，明确区分该问题和整模 BLEU 是有效作答。
- `evidence` 独立判定中心结论是否有实际引用支撑。部分回答可能引用充分，正确陈述也可能没有充足的引用。每个金标条件都返回覆盖、忠实度、理由和相应标签，另可标记幻觉、过度外推与缺证模板。严格结构检查会拒绝未知字段、未知引用、遗漏或重复的要点以及类型错误。
- 模型判定与既有引文检查和数字提示并列展示。337 条引用均通过原始授权范围、送入模型、接口、定位和快照文本检查。现有数字扫描复算了 240 段，其中 28 段有数字未在关联摘录出现，9 段没有可比较的引用标签。数字提示适合找待核对处，字面数值命中仍可能对应不同分母、对照组或对象。[评分规则](../evaluation/external/judge_rubric.py) · [匿名材料装配](../evaluation/external/judge_material.py) · [数字核验](../packages/research_core/report_review.py)

两个端点先通过模型列表及合成 JSON 请求实测。两轮采用同一评分指令和材料，使用 OpenAI 兼容的 Chat Completions JSON 输出。CPA 使用该路由的默认采样和推理配置，DeepSeek 显式禁用 thinking、温度设为 0。预检费用独立于下表。正文完全相同的两份 Docker 报告各发一次请求，以保持每个冻结槽位独立评分。

## 离线复核和真实重跑

在仓库根目录用项目 Python 环境执行。随仓库发布的引用摘录和结构化评分回执足够离线重算表格。回执含匿名 prompt 哈希、逐项判定、请求状态与用量。保留本地原始采集目录时，可用 `--captures artifacts/external-eval` 重新核对任务身份、报告字节、引用定位及摘录在快照中的位置，再用同一批回执核验 prompt 一致性。[引用摘录](../evaluation/external/judge-excerpts.jsonl) · [评分回执](../evaluation/external/judge-calibration-receipts.jsonl)

```bash
# 从发布回执重算，零模型请求
.venv/bin/python -m evaluation.external.judge --provider both --receipts \
  --output artifacts/judge-calibration/verified.json

# 从本地原始 Judge 响应重新走结构校验，零模型请求
.venv/bin/python -m evaluation.external.judge --provider both --offline \
  --output artifacts/judge-calibration/replay.json

# 真实评分。缓存缺失的报告会发模型请求
.venv/bin/python -m evaluation.external.judge --provider both --jobs 4 \
  --output artifacts/judge-calibration/run.json

# 单份冻结报告，输出 JSON 到终端
.venv/bin/python -m evaluation.external.judge --provider cpa \
  --report evaluation/external/reports/community/holdout/community-so-46356009-candidate.md
```

`--material` 可评单份独立 JSON，字段为 `question`、`gold`（每项含 `id`、`criterion`）、`markdown` 和 `excerpts`（每项含 `label`、`text`），可选 `gold_mode`，默认为 `required`。独立材料同时输出数字核对，历史评分与原始引文核验留空。

默认读取根目录 `.env` 的 `CPA_BASE_URL`、`CPA_API_KEY`、`DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY`，可分别使用 `JUDGE_CPA_*`、`JUDGE_DEEPSEEK_*` 覆盖，支持相应前缀的 `MODEL` 和命令行 `--model`。原始响应和逐次请求状态逐条写入忽略目录 `artifacts/judge-calibration/cache/`。缓存键含端点、模型、冻结报告路径、完整提示和生成参数，密钥与报告路径均不进入模型消息。重复运行复用已通过校验的响应。超时、限流、临时服务错误和无效输出最多尝试三次；已耗尽的失败行保留，显式添加 `--retry-failed` 才给这些行新的尝试额度。连接超时后供应商是否已计费取决于服务端接收情况。用时合计和中位数统计请求本身，缓存回放保留原有用量。

本次把 56 份现场判定与原始响应回放、发布回执逐条比对，三者的判定和请求用量一致。相关离线测试共 48 项通过。冻结结果验证命令核对 28 份报告的哈希和历史聚合值。

```bash
.venv/bin/python -m evaluation.external.review verify
.venv/bin/python -m pytest -q tests/test_judge_*.py tests/core/test_report_review.py \
  tests/core/test_eval_external_runner.py tests/api/test_report_review_api.py
```

## 校准结果

一致率按 28 份报告计算。联合一致要求答案三档与依据布尔值都相同。二元“答案充分”把 `partial` 和 `incorrect` 合并，二元“答案与依据均充分”只在 `full / true` 时为真。κ 为未加权 Cohen’s kappa。各矩阵的行是参照，列是被比较的 Judge。

| 指标 | CPA 对历史盲评 | DeepSeek 对历史盲评 | CPA 与 DeepSeek |
| --- | ---: | ---: | ---: |
| 联合精确一致 | 11/28（39.3%），κ 0.181 | 10/28（35.7%），κ 0.143 | 16/28（57.1%），κ 0.335 |
| 答案三档 | 21/28（75.0%），κ 0.548 | 16/28（57.1%），κ 0.336 | 19/28（67.9%），κ 0.450 |
| 答案充分（二元） | 21/28（75.0%），κ 0.473 | 16/28（57.1%），κ 0.273 | 19/28（67.9%），κ 0.400 |
| 依据充分（二元） | 17/28（60.7%），κ 0.135 | 18/28（64.3%），κ 0.186 | 25/28（89.3%），κ 0.523 |
| 答案与依据均充分（二元） | 19/28（67.9%），κ 0.250 | 14/28（50.0%），κ 0.200 | 17/28（60.7%），κ 0.313 |

答案矩阵顺序为 `full, partial, incorrect`，依据矩阵顺序为 `false, true`。

| 与历史盲评对照 | 答案矩阵 | 依据矩阵 | 判为答案与依据均充分 |
| --- | --- | --- | ---: |
| CPA | `[[7,2,0],[5,12,0],[0,0,2]]` | `[[3,9],[2,14]]` | 10/28 |
| DeepSeek | `[[9,0,0],[12,5,0],[0,0,2]]` | `[[2,10],[0,16]]` | 21/28 |
| 历史盲评 | | | 7/28 |

CPA 将 5 份历史 `partial` 提为 `full`，把 2 份历史 `full` 降为 `partial`。DeepSeek 把 12 份历史 `partial` 提为 `full`，其 12 个答案差异全在这一方向。历史判依据不足的 12 份中，CPA 放行 9 份，DeepSeek 放行 10 份，其中 9 份是共同放行。论文轨的联合一致分别是 8/16 和 7/16，社区轨均为 3/12。两份 Docker 缺证模板的四个判定均为 `incorrect / false`，四次均打了模板标记。CPA 在 21 份报告标记外推、在 2 份标记幻觉，DeepSeek 在本轮只打了模板标记。这些标记未经独立标注，数量不能用来算检测准确率。

| Judge | 成功 / 调用 | 输入 / 输出 token | 总 token | 请求中位 / 累计 | 四并发墙钟 |
| --- | ---: | ---: | ---: | ---: | ---: |
| CPA `gpt-6.2-sol` | 28/28 | 85,215 / 18,090 | 103,305 | 13.682 / 406.344 秒 | 105.560 秒 |
| `deepseek-flash` | 28/28 | 81,872 / 12,339 | 94,211 | 2.432 / 72.437 秒 | 18.978 秒 |

两轮均无重试。CPA 回执报告 2,703 个 reasoning token，已包含在输出 token 内。DeepSeek 输入含 15,488 个供应商缓存命中与 66,384 个未命中 token。按实验时段对应的公开峰价估算 DeepSeek 该轮约 **0.0348 美元**，供应商账单未核对。CPA 没有可核实的路由计费单价，保留用量与耗时。[DeepSeek 定价及时段](https://api-docs.deepseek.com/quick_start/pricing/)

## 逐题分歧

| 报告 | 历史盲评 | CPA | DeepSeek | 回查正文与摘录 |
| --- | --- | --- | --- | --- |
| [Kafka 候选](../evaluation/external/reports/community/holdout/community-so-46356009-candidate.md) | partial / false | partial / true | full / true | 结论说慢消息只会阻塞其所在分区，E7 却举出一个消费者持有两个分区的例子。CPA 标出了外推，但仍认为中心引文充分。DeepSeek 未标记范围错误。 |
| [PostgreSQL 候选](../evaluation/external/reports/community/diagnostic/community-so-62509238-candidate.md) | partial / false | partial / true | full / true | 报告没有写 `VACUUM FULL` 的排他锁，也只说大小函数测整表。DeepSeek 的理由给这两个必要条件都记了覆盖，包括明确否定用前后差值测所删行占用。CPA 找出遗漏及普通 VACUUM 回收尾页的例外，但把剩余已答内容的引文判为充分。 |
| [45% 分母基线](../evaluation/external/reports/qasper/diagnostic/7705dd04acedaefee30d8b2c9978537afb2040dc-baseline.md) | partial / true | full / false | full / true | 两者都认可 MemNN 对照，都漏掉报告把混合集的 45% 写成未见实体成绩。E2 恰在分母前截断。CPA 否定依据的理由是 MemNN 的词级粒度和署名没有被直接引到。两份原标注本身也有 `None` 与 MemNN 的分歧。 |
| [注意力增益基线](../evaluation/external/reports/qasper/diagnostic/44497509fdf5e87cff05cdcbe254fbd288d857ad-baseline.md) | full / false | full / true | full / true | 两者都正确地区分注意力结果与整模 BLEU，但用摘要中的定性说法和译文成绩支持“没有量化”。历史评审核过原文实验段，基线实际引文缺失该段，候选 E21–E23 才带入比较方法。 |
| [实体描述长度基线](../evaluation/external/reports/qasper/holdout/2e37e681942e28b5b05639baaff4cd5129adb5fb-baseline.md) | full / true | partial / true | full / true | CPA 认为报告只判断了可读材料，未达到整篇论文层面的不可答。摘录中 Table 1 只有表题，历史阅卷认可报告给出的限定。 |

## 适用边界

这套 Judge 适合提供逐条引用回查线索。联合一致率低于 40%，且两者都常把历史判为依据不足的报告放行，无法替代全部人工终审。原盲评允许评审查完整原文，Judge 只能读报告实际引用的摘录；历史评阅对哪些额外断言算实质错误、遗漏是否影响依据也存在判断空间。因而部分分歧对应清楚的漏判，部分反映可见材料或评分口径，二者都保留在统计中。

历史报告由名为 `deepseek-flash` 的路由生成，本轮也调用同名 Judge。观察到该条件下更常给满档，但一个同名路由与一个 CPA 路由同时混合了模型、服务配置和推理参数差异，无法归因于自评偏置，也无法确认别名先后映射的底层权重相同。历史盲评使用 Codex，CPA Judge 也可能共享模型家族特征。每份报告每个模型只测一轮，14 道题的两个版本彼此相关，且 Docker 两份文本相同。结果支持这批报告的描述性比较，无法估计换题、换模型版本或重复运行的稳定性。
