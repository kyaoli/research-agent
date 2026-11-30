# CPU 检索消融评测

2026-11-23。多语言 MiniLM 在 XQuAD 异语检索中找回 30/32 个金标段，BGE 在同样关闭门槛时找回 19/32 个。英语重排器改善了论文内找证据的排序，却拉低了中文及异语排序，工作台保留手动启用重排的方式。评测与索引均在 CPU 上运行，聊天模型调用为零。

## 评测范围

| 任务 | 候选范围 | 用于排序指标的题数 | 其他题 |
| --- | --- | ---: | --- |
| QASPER v0.3 dev，英文问题找论文证据 | 26 篇、1,424 段，每题检索该篇的 21–193 段 | 49 | 6 道所有标注者均判不可答 |
| CMRC 2018 dev，中文问题找答案出处 | 160 篇、553 个文本窗，每题检索全部窗 | 48 | — |
| XQuAD，英问中检 / 中问英检 | 每个方向 120 个目标语段 | 16 + 16 | 两个方向共用 16 道语义题 |

主集沿用仓库已有的 8 篇 QASPER 论文，另取 18 篇。21 道可答题有多段金标。中文窗按正文切分，再用原始答案偏移确定相关窗。XQuAD 利用官方原题与译题的相同 ID 找到对应语段，两个方向分别报告。检索时只传入问题和题目授权的候选范围。原始版本、许可、映射规则、排除条件与冻结哈希见[数据说明](../evaluation/retrieval/README.md)。

## 四路对照

每路取前 40 个 BM25 或向量候选。混合采用等权 RRF，常数 60。重排只重新排列混合候选的前 12 个，其余保持原序。四路主对照采用多语言 MiniLM、无向量分数门槛。BM25 复用工作台的 SQLite FTS5 分词、标题列和 BM25 权重。向量和重排输入原始正文。工作台实际入库会经过解析、切块，并可能在检索文本中附上章节标题。

Recall@k 是每题前 k 名命中的金标段数除以该题全部金标段数，再对可答题取算术平均。MRR 取首个命中名次的倒数，未命中计 0。单路最多 40 名，融合的去重并集最多 80 名。MRR@8 按工作台最多返回的 8 名统一截断。nDCG@8 使用二元相关性，以理想排序归一化。不可答题只计入候选覆盖和延迟。

Intel Core i7-12700，ONNX Runtime CPU，每模型 2 线程，OpenBLAS 1 线程，串行请求。每个配置先预热一题，再逐题轮换执行顺序，每路单独重新编码查询并计时。p50/p95 为 nearest-rank 毫秒数，包含取候选、融合和相应的重排。公开实验使用内存 SQLite 与范围内精确余弦扫描，排除了模型冷启动、入库、HTTP 和 Qdrant 往返。下文另列实际工作台入库与 Qdrant 回归。

### 主集与分语言结果

| 任务 | 检索方式 | R@5 | R@8 | MRR | MRR@8 | nDCG@8 | p50 ms | p95 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 主集合计 | BM25 | 0.7595 | 0.8170 | 0.6716 | 0.6648 | 0.6907 | 0.54 | 1.09 |
| 主集合计 | 纯向量 | 0.6125 | 0.6486 | 0.5150 | 0.4968 | 0.5214 | 5.11 | 6.93 |
| 主集合计 | RRF | 0.7105 | 0.7973 | 0.6313 | 0.6207 | 0.6523 | 5.53 | 7.70 |
| 主集合计 | RRF + 重排 | 0.7070 | 0.8204 | 0.5745 | 0.5669 | 0.6073 | 267.45 | 766.26 |
| QASPER | BM25 | 0.5238 | 0.6378 | 0.4206 | 0.4072 | 0.4405 | 0.74 | 1.16 |
| QASPER | 纯向量 | 0.3963 | 0.4677 | 0.3308 | 0.3043 | 0.3180 | 4.82 | 6.93 |
| QASPER | RRF | 0.4473 | 0.6190 | 0.3938 | 0.3749 | 0.4101 | 5.53 | 7.70 |
| QASPER | RRF + 重排 | 0.6037 | 0.6854 | 0.5262 | 0.5148 | 0.5178 | 392.28 | 852.26 |
| CMRC 2018 | BM25 | 1.0000 | 1.0000 | 0.9278 | 0.9278 | 0.9461 | 0.40 | 1.08 |
| CMRC 2018 | 纯向量 | 0.8333 | 0.8333 | 0.7030 | 0.6934 | 0.7291 | 5.29 | 7.60 |
| CMRC 2018 | RRF | 0.9792 | 0.9792 | 0.8738 | 0.8715 | 0.8995 | 5.53 | 8.05 |
| CMRC 2018 | RRF + 重排 | 0.8125 | 0.9583 | 0.6238 | 0.6200 | 0.6986 | 246.09 | 270.40 |

主集中，BM25 的 nDCG@8 最高。对英文论文，前 12 个候选重排使 RRF 的 nDCG@8 从 0.4101 升到 0.5178。中文则从 0.900 降到 0.699。总体 Recall@8 虽然略有提高，但工作台更早展示的证据质量下降。

### 同题控制 Embedding 与门槛

| Embedding | 门槛 | 检索方式 | R@5 | R@8 | MRR | MRR@8 | nDCG@8 | p50 ms | p95 ms |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| MiniLM | none | 纯向量 | 0.6125 | 0.6486 | 0.5150 | 0.4968 | 0.5214 | 5.11 | 6.93 |
| MiniLM | none | RRF | 0.7105 | 0.7973 | 0.6313 | 0.6207 | 0.6523 | 5.53 | 7.70 |
| MiniLM | 0.55 | 纯向量 | 0.4407 | 0.4407 | 0.3963 | 0.3947 | 0.3996 | 5.36 | 7.12 |
| MiniLM | 0.55 | RRF | 0.7491 | 0.8119 | 0.6144 | 0.6084 | 0.6493 | 5.64 | 7.91 |
| BGE | none | 纯向量 | 0.6443 | 0.7174 | 0.5501 | 0.5365 | 0.5743 | 4.62 | 6.38 |
| BGE | none | RRF | 0.7268 | 0.8101 | 0.6612 | 0.6534 | 0.6749 | 5.34 | 7.35 |
| BGE | 0.55 | 纯向量 | 0.6237 | 0.6572 | 0.5215 | 0.5155 | 0.5443 | 4.63 | 6.40 |
| BGE | 0.55 | RRF | 0.7569 | 0.7990 | 0.6617 | 0.6554 | 0.6748 | 5.34 | 7.49 |

多语言纯向量在 0.55 时只给 71/103 题返回候选，关闭门槛后为 103/103，主集 Recall@8 提升 0.2079。RRF 同样关闭门槛却使 Recall@8 从 0.8119 降到 0.7973，更多向量候选会改变融合顺序。固定无门槛、只换模型时，QASPER 纯向量 MRR 从 0.280 升到 0.331，Recall@8 从 0.481 变为 0.468。CMRC 纯向量 Recall@8 从 0.958 降到 0.833。多语言模型的收益取决于任务与指标。

主集含模型加载、FTS 与向量构建的耗时为 BGE 43.6 秒、多语言 MiniLM 52.8 秒。三份 ONNX 文件分别为 BGE 94.8 MB、多语言 MiniLM 235.1 MB、重排器 91.0 MB（十进制，仅权重）。主集开启重排后 p50 为 267.45 毫秒，未开启为 5.53 毫秒。

### XQuAD 异语诊断

| 任务 | 检索方式 | R@5 | R@8 | MRR | MRR@8 | nDCG@8 | p50 ms | p95 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 双向合计 | BM25 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.15 | 0.24 |
| 双向合计 | 纯向量 | 0.9375 | 0.9375 | 0.8531 | 0.8516 | 0.8736 | 5.26 | 6.50 |
| 双向合计 | RRF | 0.9375 | 0.9375 | 0.8062 | 0.8047 | 0.8390 | 5.38 | 6.64 |
| 双向合计 | RRF + 重排 | 0.3125 | 0.6562 | 0.2827 | 0.2534 | 0.3450 | 450.62 | 840.49 |
| 英问中检 | BM25 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.11 | 0.23 |
| 英问中检 | 纯向量 | 0.9375 | 0.9375 | 0.8467 | 0.8438 | 0.8683 | 5.21 | 6.82 |
| 英问中检 | RRF | 0.9375 | 0.9375 | 0.7530 | 0.7500 | 0.7991 | 5.18 | 6.79 |
| 英问中检 | RRF + 重排 | 0.2500 | 0.6250 | 0.2535 | 0.2190 | 0.3103 | 584.22 | 847.87 |
| 中问英检 | BM25 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.18 | 0.28 |
| 中问英检 | 纯向量 | 0.9375 | 0.9375 | 0.8594 | 0.8594 | 0.8789 | 5.26 | 5.67 |
| 中问英检 | RRF | 0.9375 | 0.9375 | 0.8594 | 0.8594 | 0.8789 | 5.38 | 5.93 |
| 中问英检 | RRF + 重排 | 0.3750 | 0.6875 | 0.3119 | 0.2878 | 0.3798 | 398.20 | 823.97 |

| Embedding | 门槛 | 检索方式 | R@5 | R@8 | MRR | MRR@8 | nDCG@8 | p50 ms | p95 ms |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| MiniLM | none | 纯向量 | 0.9375 | 0.9375 | 0.8531 | 0.8516 | 0.8736 | 5.26 | 6.50 |
| MiniLM | none | RRF | 0.9375 | 0.9375 | 0.8062 | 0.8047 | 0.8390 | 5.38 | 6.64 |
| MiniLM | 0.55 | 纯向量 | 0.7188 | 0.7188 | 0.6875 | 0.6875 | 0.6957 | 5.61 | 6.88 |
| MiniLM | 0.55 | RRF | 0.7188 | 0.7188 | 0.6406 | 0.6406 | 0.6611 | 5.68 | 6.77 |
| BGE | none | 纯向量 | 0.5312 | 0.5938 | 0.3937 | 0.3782 | 0.4301 | 4.91 | 6.29 |
| BGE | none | RRF | 0.5312 | 0.5938 | 0.3775 | 0.3620 | 0.4180 | 5.11 | 6.50 |
| BGE | 0.55 | 纯向量 | 0.0312 | 0.0312 | 0.0312 | 0.0312 | 0.0312 | 5.00 | 6.27 |
| BGE | 0.55 | RRF | 0.0312 | 0.0312 | 0.0156 | 0.0156 | 0.0197 | 5.16 | 6.51 |

同样关闭门槛，BGE 找回 19/32 个标注段，多语言 MiniLM 找回 30/32 个。后者两方向各命中 15/16。固定多语言模型，用 0.55 门槛只找回 23/32 个。BM25 在两个方向的前八名均未命中。英语 MS MARCO 重排器把跨语种 Recall@8 从 30/32 降到 21/32。双向题集很小，同一语义题的两次结果有关联。

### 不可答与模型边界

- 6 道 QASPER 不可答题在主四路中都返回了候选。多语言纯向量在 0.55 门槛下仅 2 道有候选。空结果率衡量检索行为，判断缺失事实和回答是否有据还需要下游证据检查。本次没有生成答案。
- 使用固定 tokenizer 检查正文长度，多语言 MiniLM 的 128-token 上限会截断 QASPER 的 561/1,424 段和 CMRC 的 130/553 窗。BGE 上限 512，对应 15 段和 0 窗。长段尾部证据可能对向量编码器不可见。英文重排器处理问题与正文的联合输入，上限为 512 tokens，其中文分词覆盖也有限。[多语言 ONNX 模型](https://huggingface.co/Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q) · [重排器模型卡](https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2)
- QASPER 各标注者给出的不同证据可能互为替代，CMRC 同答案的其他出处可能缺少标注。样本取自公开开发集，无法排除预训练重合。这轮使用一个固定候选和重排深度，每配置每题计时一次，没有多并发、冷启动或生产规模下的尾延迟统计。

所有模型、门槛、检索方式、检索方向的完整分组数据均已保存，含各组有候选题数与不可答题计数。[完整 TSV](../evaluation/retrieval/results.tsv) · [从逐题输出生成表格](../evaluation/retrieval/summarize.py)

## 工作台配置与恢复

项目根目录 `.env` 可配置下列选项。旧资料库默认使用原有 BGE、余弦门槛 0.55 和 RRF，重排默认关闭。

```dotenv
RESEARCH_EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
RESEARCH_EMBED_MODEL_PATH=runtime/retrieval-models/multilingual
RESEARCH_VECTOR_SCORE_THRESHOLD=none
RESEARCH_RETRIEVAL_THREADS=2
RESEARCH_RERANK_ENABLED=true
RESEARCH_RERANK_MODEL=Xenova/ms-marco-MiniLM-L-6-v2
RESEARCH_RERANK_MODEL_PATH=runtime/retrieval-models/reranker
RESEARCH_RERANK_DEPTH=12
```

向量门槛支持固定余弦值或 `none`。BGE 输出 512 维向量，在查询前加入原有中文检索指令。多语言 MiniLM 输出 384 维向量，直接编码原始查询。切换门槛或重排只影响查询。切换 Embedding 会改变向量空间，工作台核对 SQLite 中的模型标记。可在独立资料目录和集合重新入库，也可从备份恢复到新目录并向新集合重建向量，保留历史引用。重排只处理授权范围内的有效代次，模型失败时返回原融合顺序并标记降级。响应里的 `score` 继续表示候选融合分。[工作台配置](../.env.example) · [备份、迁移和恢复](stage-3-backup.md)

## 从干净检出复现

准备 Python 3.12 和锁定依赖。以下准备阶段下载公开数据及固定 revision 的 ONNX 权重。后续运行只读本机文件。已具备模型的环境可直接校验 15 个文件。

```bash
uv sync --locked
.venv/bin/python evaluation/retrieval/prepare.py
.venv/bin/python evaluation/retrieval/prepare_xquad.py

# Bash，下载本次 FastEmbed 实际读取的文件
common=(config.json tokenizer.json tokenizer_config.json special_tokens_map.json)
.venv/bin/hf download Qdrant/bge-small-zh-v1.5 "${common[@]}" model_optimized.onnx \
  --revision 46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59 --local-dir runtime/fastembed-cache/fast-bge-small-zh-v1.5
.venv/bin/hf download Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q "${common[@]}" model_optimized.onnx \
  --revision faf4aa4225822f3bc6376869cb1164e8e3feedd0 --local-dir runtime/retrieval-models/multilingual
.venv/bin/hf download Xenova/ms-marco-MiniLM-L-6-v2 "${common[@]}" onnx/model.onnx \
  --revision a09144355adeed5f58c8ed011d209bf8ee5a1fec --local-dir runtime/retrieval-models/reranker
sha256sum -c evaluation/retrieval/model-files.sha256
```

从仓库根目录执行一次离线复跑。脚本校验权重、用缓存重建并校验两个数据切片，随后依次运行主集与异语集、两种 Embedding、两种门槛。每份原始 JSON 在 `artifacts/retrieval-public/{dataset,xquad}-{multilingual,bge}.json`，包含逐题完整候选顺序、耗时、分组和汇总。分数可据此从冻结的题号与金标重新计算。[运行脚本](../evaluation/retrieval/run.sh) · [指标与评测实现](../scripts/eval_public_retrieval.py)

```bash
bash evaluation/retrieval/run.sh
```

## 回归验证

| 检查 | 实测结果 |
| --- | --- |
| 全量 Python，含历史研究轨迹回放、检索契约、越权和备份迁移 | 167 项通过 |
| Pi runner 与前端 | 36 项 Node 单测通过，runner 与 Web TypeScript 检查和隔离构建通过，4 项全新构建的报告复核浏览器用例通过 |
| 原 30 问、12 份文档、真实解析与 Qdrant，默认 BGE/RRF | 前八命中 21/21 个金标，20/20 可答题的证据齐全，0 次降级 |
| 同一 30 问，多语言 MiniLM、无门槛、前 12 项重排 | 命中 19/21，19/20 可答题证据齐全，0 次降级。q17 的甲、乙电池续航两个段落均掉出前八 |
| Qdrant 不可用、关闭重排 | 两次均由 FTS5 命中 21/21，30/30 次标记降级 |
| 阶段 0 历史探针，在工作台多语言环境变量下运行 | 原有 BGE 512 维 CPU 探针 6/6 通过，PDF、扫描页和 DOCX 引用定位通过 |
| 旧备份恢复到临时资料目录、新模型、新 Qdrant 集合 | 成功重建 6 个活动向量，用已保存证据文本检索，其原证据 ID 排第 1，定位信息一致，查询未降级 |

原 30 问含 6 道缺少相关字段、3 道跨资料库不可答、1 道无关问题。默认配置分别在 6/6、1/3、0/1 题返回了候选。多语言无门槛并重排时为 6/6、3/3、1/1。每次都检查候选所属库和文档范围、逐条回读证据快照，并验证显式越库请求被拒绝。用过的独立 Qdrant 集合均已清理。

以下命令复现测试和检索回归。历史轨迹回放需要本地既有的 `artifacts/stage2b/answers.json`。合成文件回归另需根目录 `.env` 的 Qdrant 地址、凭据和本地 Docling/OCR 模型。

```bash
export HF_HUB_OFFLINE=1 CUDA_VISIBLE_DEVICES="" OPENBLAS_NUM_THREADS=1
STAGE2B_REPLAY=artifacts/stage2b/answers.json .venv/bin/python -m pytest -q tests
RESEARCH_EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 \
RESEARCH_EMBED_MODEL_PATH=runtime/retrieval-models/multilingual \
.venv/bin/python scripts/probe_documents.py --output artifacts/retrieval-public/stage0-probe.json
npm --prefix apps/agent-runner test
npm --prefix apps/agent-runner run typecheck
npm --prefix apps/web run build -- --outDir "$PWD/artifacts/retrieval-public/web-dist"
npm --prefix apps/web run test:browser -- report-review.spec.mjs --output "$PWD/artifacts/retrieval-public/browser"
.venv/bin/python scripts/eval_retrieval.py --output artifacts/retrieval-public/synthetic-bge.json
RESEARCH_EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 \
RESEARCH_EMBED_MODEL_PATH=runtime/retrieval-models/multilingual RESEARCH_VECTOR_SCORE_THRESHOLD=none \
RESEARCH_RERANK_ENABLED=true RESEARCH_RERANK_MODEL_PATH=runtime/retrieval-models/reranker \
.venv/bin/python scripts/eval_retrieval.py --output artifacts/retrieval-public/synthetic-multilingual.json
```
