# 外部原题上的调研质量

2026-11-22，用同一 DeepSeek 模型通过工作台的公开接口提交 14 道外部原问，并对照两版的 28 份报告。七道诊断题中，答案和所引证据同时充分的从 0 道增到 3 道。另七道预留题中，两版均为 2 道。针对已发现问题的修复可以重现，这次预留成绩没有显示整体提升。[逐题评分、任务号、用量、报告路径](../evaluation/external/results.json) · [可离线阅读的 28 份发布原稿](../evaluation/external/reports)

## 这些题是谁出的

- QASPER 的提问者只看论文标题和摘要，另一批 NLP 研究人员阅读整篇论文并给答案和依据。本次按固定规则从官方 dev 取 8 篇不同论文，每篇一道题、两份原标注，包括无法从论文回答的问题。每题向工作台上传一篇完整的文本版论文，合计 431 个正文段落、67 条图表题注，关闭联网。跨组没有相同论文。[外部研究论文](https://aclanthology.org/2021.naacl-main.365/) · [冻结方法与可复建的输入](../evaluation/external/qasper/README.md)
- Stack Overflow 使用 6 位提问者发布的首版原文，保留代码、版本与业务约束。两个组各选三个不同的技术主题。这条轨道每题提供官方文档入口与域名，题目正文作为附件，网页需要实际抓取。原帖回复和评分参考均不送给待测模型。社区题的三个必要要点由项目依据官方文档事前确定。[题主、首版、许可及评分规则](../evaluation/external/community/README.md)
- 基线为 `869cc48`，预注册提交为 `4d94031`，检索与阅读修复冻结在 `3a96fd8`。先看七道诊断题复现问题，冻结修改后才在另七道题上跑两版。每题每版一次，新的资料库、会话、服务数据及向量集合分别隔离。模型为 `deepseek-flash`，每次上限 16 个模型请求和 24 次工具调用。API 提交器保存已接收回执，断线可继续收集。[步骤和启动命令](../evaluation/external/README.md) · [提交器](../scripts/eval_external.py)
- 按题打乱两版顺序，Codex 子代理核对匿名正文、实际引用摘录和原始材料，主代理复查有分歧的结论。QASPER 人类作答和项目这次的代理评分是两个环节。诊断问题已用于找错，评分者也可能认出其中的例子。预留阅卷时隐藏版本，未安排独立人工复评。[匿名材料制作及汇总代码](../evaluation/external/review.py)

时间戳保留了一处流程偏差。社区诊断题的文件哈希在北京时间 10:57:39 固定，10:57:56 启动诊断；社区预留文件在 10:59:44 才完成哈希登记。负责采集的子代理当时未读取模型报告，11:11 候选代码已冻结才启动预留评测。题库范围和整题计分原则先于首次答题确定，不能声称每份金标文件都在第一道诊断题提交前完成了冻结。[社区诊断登记](../evaluation/external/community/diagnostic/freeze.json) · [社区预留登记](../evaluation/external/community/holdout/freeze.json)

## 按整题算的结果

“答案充分”要求答全问题的必要条件与结果，且没有影响判断的实质错误。“依据充分”要求本次实际引用的摘录支撑必要结论。中心结论的引用可以充分，模型在额外比较中写错对象仍会使答案降分。每格按基线 → 候选排列。

| 外部轨道 | 题数 | 答案充分 | 依据充分 | 两者同时充分 | 模型请求 | 引文来源检查通过 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 论文诊断 | 4 | 1 → 2 | 3 → 4 | 0 → 2 | 39 → 30 | 51/51 → 50/50 |
| 社区诊断 | 3 | 0 → 2 | 0 → 1 | 0 → 1 | 27 → 29 | 26/26 → 35/35 |
| 论文预留 | 4 | 2 → 2 | 4 → 4 | 2 → 2 | 53 → 51 | 50/50 → 61/61 |
| 社区预留 | 3 | 0 → 0 | 0 → 0 | 0 → 0 | 33 → 41 | 35/35 → 29/29 |

两版分别用 152 和 151 次模型请求、199 和 198 次工具操作，供应商返回的总 token 合计分别为 1,307,986 和 1,359,843。没有据此推算费用。引文检查逐个看授权、模型是否实际收到、接口响应、原文定位和快照文本匹配。Docker 题的两份报告只有缺证模板，均计“未答对”。正式对照前，另有四次隔离启动缺少 Node、实际模型调用为零的失败，已保留回执，运行环境修正后重新建立基线。[启动故障与诊断过程](../evaluation/external/diagnosis.md)

## 一份报告怎样从原题查回原文

**论文中的 45% 到底是谁的成绩。** 原文第 61 段先讲词级模型难以泛化到新实体，后半句才说明 45% 属于混合集合。基线 E2 恰好截在分母之前，正文写成“未见实体”。先为完整标题预留空间的切法，把整篇索引从 134 块增加到 150 块；改为正文优先、剩余空间放标题，得到 127 块，原文定位仍有完整标题。按历史三次查询离线重放，完整分母句排第 2、6、1。候选报告正确写出混合集，但又把数据需求与哪个外部系统比较写混，所以整题仍是“部分”。[论文](https://arxiv.org/abs/1604.00727) · [边界和排名实测](../evaluation/external/qasper/chunk-replay.json) · [原报告](../evaluation/external/reports/qasper/diagnostic/7705dd04acedaefee30d8b2c9978537afb2040dc-baseline.md) · [候选报告](../evaluation/external/reports/qasper/diagnostic/7705dd04acedaefee30d8b2c9978537afb2040dc-candidate.md)

**asyncio 提问者要区分两类错误。** 原帖要求致命错误取消其他任务，非致命错误只记录，控制台路径显示 Python 3.6.8。基线搜索命中第 17 段，随后按文档 ID 读 5 段，工具仍从帖尾开始。修复后，同一调用从第 1 段开始，包含第 2 段的处理要求；传入证据 ID 依旧围绕命中阅读。候选实跑在第 26 条事件读整份文档，随后补读后文。报告给出了分别处理两类错误的思路，关于任务取消、等待清理的一处引用只说明一般 Future 行为，整题依据仍不足。[首版提问](../evaluation/external/community/diagnostic/questions/so-59073556.md) · [原文复演](../artifacts/external-eval/validation/source-read-original-replay.log) · [同题候选报告](../evaluation/external/reports/community/diagnostic/community-so-59073556-candidate.md)

## 预留题揭示的边界

- 论文预留一题从“部分”变成“充分”，同时另一题退步。候选正确解释了实体链接的歧义与粒度，不再添加“抽出的实体太少”；在情感预测系统那道题上，它把单个 SVM 在悲伤类别上的结果写进总体判断。两版最终都是 2/4。[实体链接报告](../evaluation/external/reports/qasper/holdout/ef7212075e80bf35b7889dc8dd52fcbae0d1400a-candidate.md) · [情感评测报告](../evaluation/external/reports/qasper/holdout/cc354c952b5aaed2d4d1e932175e008ff2d801dd-candidate.md)
- Kafka 候选能引到已提交的 offset 和 poll 超时条件，却把“其他消费者仍可继续”扩大成“只会阻塞这一分区”。其所引 E7 本身就举了每个消费者持有两个分区的例子。Redis 两份回答都漏了从已有 RDB 安全切换到 AOF 的步骤，也无法从给定的 90 MB 推算负载开销。[Kafka 报告](../evaluation/external/reports/community/holdout/community-so-46356009-candidate.md) · [官方依据逐项登记](../evaluation/external/community/holdout/gold.json)
- Docker 两版均只拿到用户帖，没有拿到官方网页正文。两次各发起 15 次抓取，各用完 24 次工具操作。基线 14 次抓取返回无正文，候选 13 次，候选还有一次超时，两版各有一次 URL 超出任务范围。无正文来自抓取供应商的 404 映射，日志无法据此判断 Docker 官网当时是否可用。两版最终交付相同的缺证模板，零引用。[官方页面与题目](../evaluation/external/community/holdout/cases.json) · [缺证原稿](../evaluation/external/reports/community/holdout/community-so-25943274-candidate.md) · [抓取服务错误映射](../packages/research_core/web_provider.py)

该样本为 14 道公开英文题，论文轨没有图像识读，社区轨指定了官方入口。模型可能见过公开题，每版每题只跑一次，网页、模型输出和耗时会变。诊断改善不能外推为一般准确率。正式对照之后的完整长问题输入和浏览器验收另见[正常用户演示](../examples/asyncio-cancellation/README.md)。
