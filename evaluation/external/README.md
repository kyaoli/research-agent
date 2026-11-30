# 外部真实问题评测

2026-11-22 开始。基线固定为 `869cc4804cb810492a2049c22dca01a3bf23d2eb`。下面的取题、切分和计分约定在第一次向产品提交评测问题之前写下。

## 题从哪里来

- **论文长文。** QASPER 的问题由只看过标题和摘要的 NLP 从业者提出，答案与依据另请从业者阅读论文后标注。使用官方发布的原题、论文和原标注。每题单独上传整篇论文的文本版，按论文隔离诊断与预留两组。[原论文](https://aclanthology.org/2021.naacl-main.365/) · [作者发布的数据](https://huggingface.co/datasets/allenai/qasper)
- **实际软件工程问题。** 选用已有公开社区原帖，记录作者、原题、日期、选题理由及原始链接。给工作台的输入只含提问与允许访问的官方文档入口。同一主题只进入一组。评分侧预先用官方文档给出必要要点和证据位置。

这两组分别检验从长文找到决定性证据，以及在真实提问的条件下查证官方资料。采样遵循两轨各自公布的规则，不按产品是否会答选题。公开题有可能出现在模型训练数据中。每题都单独检查本次报告所引依据。

## 怎样运行

1. 固定两轨的输入清单、评分参考和文档摘要。论文上传件中排除问题和答案标注。社区评分参考、讨论回复和要点评语均留在评分侧。
2. 用隔离的 FastAPI 工作台、SQLite 数据目录和 Qdrant 集合跑深度调研。每题新建会话，经过正常上传和提问接口，实际调用同一 DeepSeek 模型。保留请求、终态、报告、逐次工具事件、证据原文、用量和耗时。问题、权限、模型配置和产品预算在同题复跑中保持一致。
3. 先只运行诊断题。沿基线的报告、原文和工具输入输出复现故障，形成针对性的产品改动与回归用例。候选代码冻结后，再跑两版的预留题。看到预留成绩后的进一步改动须另列实验，不能把该批题重新当作未见题。
4. 失败、超时、拒答和只交付部分成果的尝试都进入分母。提交回执用于恢复采集；对同一道题显式重做时保留原失败。运行预算与记录的外部服务错误一起报告。

### 复现一题

在项目根目录执行。原题、来源许可、冻结摘要和采集方法见 [QASPER](qasper/README.md) 和 [Stack Overflow](community/README.md)。以下步骤可先检查材料和已归档的成绩，不调用模型。

```sh
python evaluation/external/qasper/prepare.py
python evaluation/external/qasper/prepare.py --check
python evaluation/external/community/verify.py --split diagnostic
python evaluation/external/community/verify.py --split holdout
python evaluation/external/review.py verify
```

要重新答题，先按[项目环境说明](../../README.md)准备该产品版本的依赖、模型配置、Qdrant 和本机 Tailscale 地址。开一个独立工作台，数据目录、端口、向量集合各自独立。基线与候选各使用对应 Git 版本的产品代码，评测提交器使用包含此目录的版本。Node.js 22.19 或更高版本须位于启动该 API 的进程 PATH。

```sh
RESEARCH_DATA_DIR="$PWD/artifacts/external-eval/my-service" \
RESEARCH_QDRANT_COLLECTION=research_external_my_service \
RESEARCH_APP_PORT=18118 python scripts/stage1.py serve
```

另开一个终端，在提交器所在的项目根目录执行。将 `product_revision` 设成上一步实际启动的 Git 提交。默认只预览新任务或采集已有回执，加 `--execute` 后才上传原件并发起实际模型调用。服务端接受提问后若连接中断，对同一输出目录、标签和产品版本重跑会按回执继续采集。

```sh
product_revision=$(git rev-parse HEAD)
.venv/bin/python scripts/eval_external.py \
  --cases evaluation/external/community/diagnostic/cases.json \
  --case community-so-59073556 --split diagnostic --run-label candidate \
  --output artifacts/external-eval/my-runs/community \
  --base-url "http://$(tailscale ip -4):18118" --service-revision "$product_revision" --execute
```

每个题号各有一份 JSON，`request` 是真正发送的提问，`result.report` 是实际发布的报告，`trace` 保存工具请求与执行事件，`citation_checks` 可查看模型收到的证据和来源快照。完整两版运行收集后，用 `review.py packets --track community --split holdout` 生成匿名报告对；评分文件按轨道和组保存，再用 `review.py summary --output evaluation/external/results.json` 汇总并归档逐字节的报告。命令默认从 `artifacts/external-eval/runs/<轨道>/<baseline 或 candidate>/<分组>/` 取数，可用 `--artifacts` 更换根目录。

## 如何判分

以整道问题为主计数单位。先读冻结的外部答案或要点和原始材料，再逐条看报告的中心判断与所引摘录。**答案**给出“充分 / 部分 / 未答对”三级。充分要求覆盖问题的必要条件与结果，且没有改变判断的实质错误。部分表示答到一部分但缺条件或含重要错误。**依据充分**单独判断，必要结论应能从报告实际引用的片段推出。无答案题须明确原文无法确定，且没有用猜测补出结论。没有形成可评回答的任务计为未答对、依据不足。

QASPER 可接受与任一合理原标注等价、且经论文核对的答案。原标注分歧、缺失表格图像或系统采用不同语言时保留说明。社区按各题预列的官方要点核对，接受证据充分的等价解法。每条评语保留报告中的标签、原始位置和不能支持的具体判断。引用能打开、报告完整性标记、模型请求数、工具步数和 token 单列，都不替代语义判分。

预留结果给评分者时打散同题两份报告的顺序，隐藏产品版本。核对存在争议的结论后再揭开版本并汇总。评分人员与人工标注资料的作者分别记录。样本内结果不外推为通用准确率。
