# 社区原问评测

语料来自六位 Stack Overflow 用户的公开提问。每题保留首次发布时的标题和完整正文。选择题目和编写评分要点时没有运行待测模型。两个组分别冻结于 2026-11-22，均有三道题、九个预先写定的要点。

| 用途 | 预选主题 | 原题、题主、发布日期与许可 |
| --- | --- | --- |
| 诊断 | PostgreSQL 行删除与磁盘占用、Python 并发任务取消、Git 合并后的撤销 | [诊断组原帖登记](diagnostic/cases.json) |
| 预留 | Redis 持久化、Kafka 消费组进度、Docker 构建分层 | [预留组原帖登记](holdout/cases.json) |

## 选取和署名

先定六个互不重叠的技术主题，再找包含机制、适用条件或具体取舍的历史原问。优先选择仅凭作者文字、代码和所属项目的官方文档就能讨论的题目。候选中有一篇需要看提交历史截图，另一篇直接引用其他论坛答案，均在选题阶段排除。这里是人工目的抽样。六道英文公开问题不能代表社区问题分布，也可能出现在模型训练资料中。

每道题的 `cases.json` 条目保留题主名称、可获得的作者主页、原帖 URL、首发时间、第一版修订 GUID、原始 Markdown 地址及许可链接。正文只统一换行并保留一个文件结尾换行。作者的拼写、数字和代码照录。题目版权归各自作者，诊断组首版使用 CC BY-SA 4.0，预留组首版使用 CC BY-SA 3.0，版本依据是 Stack Exchange 修订 API 的 `content_license`。Python 问题中作者引述了一段当时的 Python 文档并附原链接，引述属于原始提问。[Stack Overflow 许可说明](https://stackoverflow.com/help/licensing) · [第一版修订的 API 字段](https://api.stackexchange.com/docs/types/revision)

## 给研究助手的输入

正式对照时工作台问题字段最多 500 字符。将 `question` 中的首发标题用作问题，上传 `documents` 中的初版 Markdown 正文。联网范围按本题 `web_domains` 配置，可在提示中附 `web_urls` 的官方页面入口。精确章节、评分要点、归档元数据、论坛网址和回答都留在评测端。两组各自的 `freeze.json` 记录标题清单、正文文件、评分文件的 SHA-256。对照结束后工作台扩展了深度调研的问题长度，这份冻结协议仍使用原表示。

每题 `gold.json` 列出三个可逐项核对的预期回答，注明官方文档 URL、具体章节或表项以及英文查找词。核分时读报告的原话、引用的实际摘录与对应原文，逐项判断答案和证据是否充分。脚本检查文件字节、修订元数据、官方定位和查找词，结论含义需要评阅者判断。原帖没有重现环境的完整信息时，需保留相应条件，例如 Redis 的具体性能取决于实际负载。

## 复验

在项目根目录运行以下命令。默认读仓库内的冻结文件，加 `--online` 会查询 Stack Exchange 修订 API、取得原始 Markdown 并核对官方页面。脚本使用 Python 标准库，不发起研究任务。

```sh
python evaluation/external/community/verify.py --split diagnostic
python evaluation/external/community/verify.py --split holdout
python evaluation/external/community/verify.py --split diagnostic --online
python evaluation/external/community/verify.py --split holdout --online
```

初次抓取所用的机器接口为 `GET /2.3/posts/{question_ids}/revisions`，固定为 `revision_number=1` 并按修订 GUID 读源文本。复验按 GUID 查询，之后的编辑不会改变选定版次。首次采集的修订 API 响应、官方页面 HTML、获取时间与校验值保存在本机 `artifacts/external-eval/community/`。
