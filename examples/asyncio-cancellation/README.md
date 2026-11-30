# 复现真实求助：一个协程失败后，哪些任务应该继续？

2019 年，提问者在 Python 3.6.8 上遇到一个现象：子任务抛错后对 `gather` 调用取消，7 秒的任务仍然跑完。他希望致命错误取消其他任务，非致命错误只记录并继续。本示例使用帖子的第一版、匹配版本的完整官方说明与标准库源码。[原提问及作者](https://stackoverflow.com/q/59073556) · [首版原件与许可](../../evaluation/external/community/diagnostic/cases.json)

## 两分钟现场演示

1. 接入个人 Tailnet，打开[调研工作台](http://<tailscale-ip>:18111/)，选择资料库「演示 · Python 3.6 任务取消与异常处理」中的已有对话。它通过 Chromium 提交了 1,910 字符的完整问题和 3 份文件，运行时关闭联网。打开已保存的报告和逐段核对面板无需调用模型。[逐字发布稿](report.md) · [真实任务轨迹](http://<tailscale-ip>:18111/api/tasks/7c257b39d06548f5b1723f7072b157c0/trace)
2. 在报告中看 E61，确认控制台确实打印了 7 秒任务。打开 E1、E16，对照官方说明核对异常传播和取消正在运行的外层 Future 的区别。实现中，`gather` 的子任务回调通过 `outer.set_exception(res)` 完成外层 Future；`_GatheringFuture.cancel()` 遇到已经完成的外层会返回 False。本例中事后取消无效，7 秒的任务得以继续。[3.6.8 官方说明](https://github.com/python/cpython/blob/v3.6.8/Doc/library/asyncio-task.rst#L552-L574) · [取消的实现](https://github.com/python/cpython/blob/v3.6.8/Lib/asyncio/tasks.py#L553-L566) · [传播异常的回调](https://github.com/python/cpython/blob/v3.6.8/Lib/asyncio/tasks.py#L622-L643)
3. 再打开 E46。报告将 `_wait_for_one` 写成 `gather` 的传播路径，原文件里它实际属于 `as_completed`。这一处引文可以打开，机制解释仍有错。报告最后提出保存 Task 引用、在子任务内记录非致命异常、遇致命异常时取消同伴并等待收尾，方向与 3.6 的 API 相容。`return_exceptions=True` 单独使用会等所有任务，不能保证致命错误一出现就停止。此次没有在 3.6.8 解释器执行改写方案。[E46 所在函数](https://github.com/python/cpython/blob/v3.6.8/Lib/asyncio/tasks.py#L412-L464) · [发布时的引用、哈希与用量](run.json)

这份报告 16 次模型请求、17 次工具操作，14/14 个引用均通过来源检查，报告标为“部分成果”。Markdown、PDF、Word 下载和窄屏刷新均在已部署页面上验证。[本机浏览器运行记录](../../artifacts/external-eval/validation/archives-live.log)

## 重跑同一题

在项目根目录把 CPython v3.6.8 的两份原件下载为文本，扩展名用于工作台上传。下面两个 SHA-256 锁定此次使用的实际字节。原问按 Stack Overflow 首发修订及 CC BY-SA 4.0 署名，上传用文件与完整输入均可核对。[user4385532 的首版](https://stackoverflow.com/revisions/F486A226-D168-4421-A340-36588AE14026/view-source)

```sh
mkdir -p artifacts/external-eval/example-sources
cd artifacts/external-eval/example-sources
curl -fsSLo python368-asyncio-task.txt https://raw.githubusercontent.com/python/cpython/v3.6.8/Doc/library/asyncio-task.rst
curl -fsSLo python368-tasks.txt https://raw.githubusercontent.com/python/cpython/v3.6.8/Lib/asyncio/tasks.py
sha256sum python368-asyncio-task.txt python368-tasks.txt
```

- `python368-asyncio-task.txt` 应为 `436067c88594b8024a2c8e8c235f0cd64f6c5083e46cfd9d3c6b0931fa434755`。
- `python368-tasks.txt` 应为 `9cb101f9a1a6e7be287b6d69f342d09b426c6a9c909f800ef5a3e6e167aa1878`。

在新资料库上传这两个文件与[首版提问 Markdown](../../evaluation/external/community/diagnostic/questions/so-59073556.md)。选中三份文档，选择深度调研，关闭联网，把[本次完整输入](question.md)原样粘贴，发送后等待终态。重新运行会消耗模型额度，输出可能不同。

## 如何理解另外几次浏览器运行

以下均有真实回执，独立于 14 题正式对照。五次浏览器尝试及任务号见[运行清单](run.json)。

| 用户输入和来源 | 运行结果 |
| --- | --- |
| 短标题、原帖附件、指定 Python 官网 | 13 个引用。正确说明异常传播和取消时机，漏掉用户要求区别对待两类错误。 |
| 1,972 字符的原帖、原帖附件 | 验收切换模式后联网开关被重置，实际仅查本地。报告识别了 3.6.8 与两类异常，缺少外部解释。 |
| 同一长题，确认联网与允许域名 | 首次连接模型未获得 HTTP 响应，1 次请求、0 次工具调用，任务失败。 |
| 从工作台任务列表重试上一条 | 保存 27 条片段，用尽 24 次工具操作，最终仍发布零引用的缺证模板。模型综合结果未能利用已经查到的材料。 |
| 1,910 字符的完整提问、原帖及两份对应版本的官方材料 | 给出原作者环境适用的处理思路和可核对的证据，上文指出其实现调用链的错引。 |

将官方资料随问题上传可以复现版本约束，这次演示的文档条件不同于联网答题，不计作同条件的第三个成绩。
