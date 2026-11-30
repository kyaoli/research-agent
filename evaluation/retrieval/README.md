# 中英文段落检索评测集

冻结切片含 97 道可答题和 6 道人工标注的不可答题。两组分别衡量英文论文内找证据、中文多文档库中找答案出处。两组均沿用原语言的提问。全量候选段包括入选来源中没有被本次题目标注的段落。

| 来源 | 候选范围 | 可答题 | 有多段金标的题 | 不可答题 |
| --- | --- | ---: | ---: | ---: |
| QASPER v0.3 dev | 26 篇的 1,424 段，每题限该篇的全部正文段，单篇 21–193 段 | 49 | 20 | 6 |
| CMRC 2018 dev | 160 篇的 553 个文本窗，每题搜索全部 553 窗 | 48 | 1 | 0 |

## 复现

在仓库根目录执行。首次可联网准备两个公开数据文件。第二条命令只读本机下载件，按字节还原同一份数据。脚本只依赖 Python 标准库。

```bash
python evaluation/retrieval/prepare.py
python evaluation/retrieval/prepare.py --offline
```

输出位于 `artifacts/retrieval-public/dataset.json`。输入文件与输出均受 SHA-256 校验，最终摘要为 `2b3be37d58006651ea589f4025e6eeabe4d72da4f6d41d6488dca3b093235d49`。仓库保留题目 ID、分组、各候选池大小与哈希，原文和金标由固定下载件重建。[冻结清单](manifest.json) · [抽样和解析代码](prepare.py)

## 抽样和证据映射

- **英文。** 先加入仓库原有外部评测的 8 篇，再按论文 ID 的稳定哈希取补充论文至 26 篇。新增论文至少有 20 个正文段和 2 道证据可映射的可答题。每篇的问题按原 ID 的稳定哈希排序，至多取 2 道可答、1 道不可答。可答要求所有作答标注都判为可答，每一份都有证据，所有证据均能逐字唯一匹配原文正文段。取标注者所选段的并集作为二元相关性集合。全部作答者明确标为不可答才进入不可答组。歧义段、仅图表证据、可答性分歧和缺失标注的题跳过。每一候选段保留论文题名和正文，不含作答字段。段 ID 的两级数字分别为零起始章节与段号。
- **中文。** 采用 CMRC 2018 官方 SQuAD 格式 dev。按段 ID 的稳定哈希取 160 条互异原文，覆盖 160 个题名。先仅看正文，从头生成无重叠的最长 180 字符窗。若距起点第 81–180 个字符之间有中文句末标点，优先在最后一个标点后收束。末窗到文末。按原题 ID 的稳定哈希从每条记录最多取一题，累计 48 题。保留原始问题，并要求每份答案的字符偏移与文字精确相符且整段答案位于单个窗内。各份标注所指窗的并集是金标。含同样答案文字的其他窗不会自动获判相关。窗 ID 含原始段 ID 以及左闭右开的字符区间。
- 哈希排序采用 `SHA256("retrieval-public-v1:" + 原始 ID)` 的 UTF-8 十六进制摘要升序，无需随机数种子。候选文本来自原材料，题目、作答和证据标记单独保存。脚本校验题号、段号和每个金标所属检索范围。

QASPER 中两个独立标注者可能给出可互相替代的证据。因而模型即使找到了足以作答的一个段落，Recall 也可能小于 1。CMRC 原任务是根据指定正文抽取答案，源标注只指向该正文。全库可能含未标注、也能回答同一问题的窗。两种候选范围不同，分语言结果同时反映语种和任务难度。该切片使用公开 dev，无法排除预训练重合，异语查询另见下文的独立 XQuAD 诊断。

## 来源与许可

QASPER 由 Pradeep Dasigi、Kyle Lo、Iz Beltagy、Arman Cohan、Noah A. Smith、Matt Gardner 发布，数据卡列 CC BY 4.0。原论文另有各自的署名与许可，arXiv ID 记录在候选范围中。用仓库已有的官方压缩包及成员摘要校验 `qasper-dev-v0.3.json`。[QASPER 论文](https://aclanthology.org/2021.naacl-main.365/) · [数据卡和许可](https://huggingface.co/datasets/allenai/qasper/blob/fdc9d8214fbab5dd782958601db4d678e6934a54/README.md) · [原包与成员校验值](../external/qasper/provenance.json)

CMRC 2018 由 Yiming Cui、Ting Liu、Wanxiang Che、Li Xiao、Zhipeng Chen、Wentao Ma、Shijin Wang、Guoping Hu 发布。上游仓库采用 CC BY-SA 4.0。本文记录了用于段落检索的切窗、选题和标注转换。使用版本 `c0eb1b6ba219847457e6af3180da722bbeb656af`，下载件 SHA-256 为 `e9ff74231f05c230c6fa88b84441ee334d97234cbb610991cd94b82db00c7f1f`。[CMRC 论文](https://aclanthology.org/D19-1600/) · [官方 dev 文件](https://github.com/ymcui/cmrc2018/blob/c0eb1b6ba219847457e6af3180da722bbeb656af/squad-style-data/cmrc2018_dev.json) · [上游许可](https://github.com/ymcui/cmrc2018/blob/c0eb1b6ba219847457e6af3180da722bbeb656af/LICENCE)

## XQuAD 异语检索诊断

独立切片对同一语义题做两次查询。16 道英文原题只检索 120 段中文版，16 道对齐的中文译题只检索对应的 120 段英文版。两方向均采用官方的人工翻译与原始题 ID，不需要翻译服务。XQuAD 由 Mikel Artetxe、Sebastian Ruder、Dani Yogatama 发布，基于 SQuAD v1.1 的公开 dev，按 CC BY-SA 4.0 发布。[XQuAD 官方数据和论文](https://github.com/google-deepmind/xquad/tree/7d30520c717524000f0d9d2f9c10a069acd9d285) · [上游许可](https://github.com/google-deepmind/xquad/blob/7d30520c717524000f0d9d2f9c10a069acd9d285/CC-BY-SA4.0.txt)

```bash
python evaluation/retrieval/prepare_xquad.py
python evaluation/retrieval/prepare_xquad.py --offline
```

脚本按每段包含的原始题号集合精确对齐译文，用集合中最小原题号的稳定哈希取 120 对。按顺序从 16 个互异主题各取一题，确认英文、中文的所有原标注答案均能在相应正文偏移处定位，再将对应的目标语段作为金标。两个候选库都舍弃题名，因为中文版保留了英文题名。题号的语言前缀指示提问语言。`dataset` 字段指示检索方向。两方向仍可能共享人名缩写和数字。此诊断只有 16 个独立语义问题，测量语种转换后找回已知出处的能力，单独报告。[冻结清单](xquad-manifest.json) · [对齐与抽样实现](prepare_xquad.py)
