# QASPER 学术长文问答

这条评测让工作台面对研究者真正读论文时提出的问题。Dasigi 等人在 NAACL 2021 发表的 QASPER 共收录 1,585 篇 NLP 论文上的 5,049 道题。提问者是经常阅读 NLP 论文的研究生和从业者，提问界面只展示标题与摘要。另一组从业者读文章、给答案或标记无法回答，并选出证据段落或图表。数据卡提醒读者，标注者的经验会有差异。本切片要求提问者自报 NLP 经验为 2–5 年或超过 5 年。题目用原英文提交，拼写也按原件保留。[原始论文 §2](https://aclanthology.org/2021.naacl-main.365/) · [Allen Institute 数据卡](https://huggingface.co/datasets/allenai/qasper/blob/fdc9d8214fbab5dd782958601db4d678e6934a54/README.md)

## 冻结样本

两组均来自 QASPER **v0.3 的官方 dev**。本地诊断与预留之间的论文和题目交集均为空。每组使用四篇论文、四道题，每题两份独立作答，共保留 16 个原始作答标注。两组共保留官方正文 431 段、67 条图表题注。单篇正文 3,313–5,283 个空白分词。工作台只接收一篇论文与当前这一道问题，联网关闭。

1. 按论文 ID 的 UTF-8 字节计算 SHA-256，大整数偶数分诊断，奇数分预留。保留正文至少 2,500 个空白分词、论文题名包含指定 NLP 主题的条目，排除题名、摘要或问题中指定的生物医学及攻防等主题词。要求题目至少五词，至少有两位不同的原始作答者。主题正则和字段条件可在脚本核查。[抽取代码](prepare.py)
2. 每组各取四类。第一类要求全体标注者一致为无法回答。另外三类的每份标注都需答为可回答，其证据全部能唯一定位到本篇正文段落。其中一个标注至少选到跨章节的两个段落、同一章节的两个段落，或者至少给出两个抽取答案片段且有人选到两个段落，分别形成三个类别。这些类别描述人的标注行为，同义答案或另外一条更短的论证路径都可能成立。
3. 按上述四类依次分配。候选按 UTF-8 字符串 `qasper-external-v1:` 加原问题 ID 的 SHA-256 升序排列，每类取首个尚未使用的论文。公开题单最后按问题 ID 排序。筛选过程中发现预留桶里满足一致拒答的论文最少，冻结前先分配这一类；源数据、规则和题单均在第一次工作台答题前确定。此次小样本刻意覆盖跨段阅读和拒答，得分只适用于本次切片。

| 组别 | 公开题单 SHA-256 | 独立金标 SHA-256 |
| --- | --- | --- |
| 诊断 | `283fd75637f9893565dac0becdae3e0384925136241ae28cf101a2fef5827d2c` | `f7eba120ec6dc9e65d745e027172f2d0efe49a990a96206c0d6ddb259abfb094` |
| 论文级预留 | `c2d1eac1ffa57fc66feda8680028bc9752db5c199becb2772e8a28e0c2057c8a` | `52a61de0de7113fddcdd1be31447eaf35dbae97b313ca064b616cad84a890f05` |

## 复现与读取

在项目根目录运行，使用 Python 标准库。首次运行按发布者的校验值下载官方压缩包，第二条命令在本地按字节核对两组题单、金标和论文输入。可用 `--split diagnostic` 单独复现诊断组。

```bash
python evaluation/external/qasper/prepare.py
python evaluation/external/qasper/prepare.py --check
```

每组的 `cases.json` 是提交器可读的数组。`id` 是 QASPER 的原始 problem ID（字段名 `question_id`），`paper_id` 是 arXiv ID，`question` 是原问题，`documents` 只列该篇论文，`document_sha256` 锁定上传字节。`web_urls` 和 `web_domains` 为空。`source_url` 用于事后核对来源。`source_record_sha256` 和 `question_record_sha256` 分别核对官方 dev JSON 中整篇记录和整题记录，以排序键、无多余空白、保留 Unicode 的 UTF-8 JSON 字节计算。[诊断题单](diagnostic/cases.json)

`gold.json` 仅供评审，键为原问题 ID。每份 `annotations` 保留官方 `annotation_id` 和整个 `answer` 对象，包含有无答案、抽取片段、自由作答、是非答案、证据整段与原标注者划出的句子。另列 `evidence_locations`，对应原论文的零起始章节和段内段落下标、章节名和该段文本的 SHA-256。可将报告的作答与每份完整标注对照，再核实其引用实际支持哪些结论。多份标注往往表达不同，不宜逐字匹配整份长报告。预留组只用于修复完成后的最终验收；共享工作区里的文件隔离依赖评审和修复流程遵守该安排。

上传材料在 `artifacts/external-eval/qasper/papers/<paper_id>.md`。生成器只读论文标题、摘要、各节题名、各节的每一段和图表题注。正文中本来就含能作答的句子。QASPER 的 `qas`、其它问题、标注答案、证据标记、题库来源地址均不会被拼入论文。已核对八份输入均逐段包含原论文正文与全部题注，所属论文的原题文本没有出现在输入中。发布包另提供图表位图，本文本轨保留官方提供的图表文字字段（题注）；入选可答题的每份证据标注均只依赖正文段落。公式、交叉引用与段落边界沿用 S2ORC 的转换结果。此轨没有验收图片识读、开放网络检索或跨论文综合。

## 来源、版本与署名

[机器可读来源与冻结清单](provenance.json)记录版本、许可、原包及两组文件摘要。原始数据归档名为 `qasper-train-dev-v0.3.tgz`，共 10,835,856 字节，SHA-256 为 `a28fdf966db827bcee3d873107d6b6669864fb7ca8fbf73a192f5e39191bdb5a`。抽取的成员 `qasper-dev-v0.3.json` 共 11,398,686 字节，SHA-256 为 `2ae7ee62a65b1c4225791c70de80c2aad4e8998cf1fd4f09a53103db4f21af93`。下载包放在 `artifacts/external-eval/qasper/downloads/`。题单与金标以该发布版本为准；arXiv 后续更新不改变本地题单。[官方原包](https://qasper-dataset.s3.us-west-2.amazonaws.com/qasper-train-dev-v0.3.tgz) · [发布者的版本和校验值](https://huggingface.co/datasets/allenai/qasper/blob/fdc9d8214fbab5dd782958601db4d678e6934a54/dataset_infos.json)

QASPER 作者为 Pradeep Dasigi、Kyle Lo、Iz Beltagy、Arman Cohan、Noah A. Smith、Matt Gardner。数据卡标注 CC BY 4.0。原论文的伦理说明记录了研究团队依据 Unpaywall 选择 CC-BY-* 论文的过程。各原论文另有署名与权利说明，作者当前 arXiv 投稿页面的许可与数据卡许可分别记录；本次八篇当前 arXiv 投稿页均列 arXiv 非独家传播许可，QASPER 发布件没有给每篇正文的 arXiv 修订号。因此不能从数据卡推断今天的每个 PDF 单独适用同一种许可。本地加工只涉及选题、划分、Markdown 排版、定位与哈希，保留官方标注。[数据许可](https://huggingface.co/datasets/allenai/qasper/blob/fdc9d8214fbab5dd782958601db4d678e6934a54/README.md#licensing-information) · [作者的伦理说明](https://aclanthology.org/2021.naacl-main.365.pdf) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · [诊断论文署名及原站许可](diagnostic/paper-sources.json) · [预留论文署名及原站许可](holdout/paper-sources.json)
