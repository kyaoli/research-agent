# Python 3.6.8 中 gather 取消无效的原因与修正写法

## 研究问题与范围
本报告依据上传的 Python 3.6.8 官方文档与标准库实现，解释提问者的输出为何是“2 秒成功、随即打印 Fatal error、7 秒任务照常结束”，并给出适配 3.6.8 的处理方案。范围限于 asyncio.gather 的取消、异常传播与 return_exceptions 语义，不涉及 3.7+ 新增接口。

## 主要发现
- Python 3.6.8 官方文档如何描述 asyncio.gather 的取消与 return_exceptions 行为？：gather 返回聚合 future；默认第一个异常立即传播到外层，子任务不被取消；3.6.6 起取消外层会传播给子任务。 [E1] [E16] [E4] [E6]
- Python 3.6 实现（tasks.py）中 gather 如何处理子任务异常与 outer future 状态？：_GatheringFuture 只有在未完成时才将 cancel 请求传给子任务；_wait_for_one 直接 result() 使外层先以异常完成。 [E9] [E29] [E30] [E13] [E46]
- 示例中 gather 外层 future 为何已被异常标记完成而 cancel 无效？：异常已使外层 future 处于 done，cancel() 对已完成的 future 返回 False，不会取消子任务，故 7 秒任务继续。 [E10] [E29] [E61] [E1]
- 适用于 Python 3.6.8 的正确写法（显式管理任务并区分致命/非致命异常）是什么？：应先 ensure_future 拿到 task 列表，在 except 中逐个 cancel 并对每个 await 以抑制 CancelledError。 [E8] [E56] [E59]

## 逐项分析
首先，return_exceptions 默认为 False，此时第一个异常会立即传播给返回的 future，其余子任务并不会因此被取消 [E1] [E6]。文档又说明：若取消的是外层 future，则所有尚未完成的子任务都会被取消；若只是某个子任务被取消，则视同抛出 CancelledError，外层 future 不会变成取消状态 [E16]。3.6.6 起还规定，无论 return_exceptions 取值如何，gather 自身被取消都会向外传播 [E4]。

其次看实现。_GatheringFuture 继承 Future，并重写了 cancel()，其注释说明它想“像 Task.cancel() 一样”取消所有子任务，而不是立即把自身标记为已取消 [E9] [E29]；构造函数中保存子任务列表并置 _cancel_requested 标志 [E30]，子任务完成时通过 add_done_callback 注册回调 [E13]。内部 _wait_for_one 取到已完成子任务后直接调用 f.result()，注释注明“可能抛出 f.exception()”，异常由此交给了外层 future [E46]。因此外层 future 是先被异常置为完成态。

第三，回到提问者的输出。程序在 5 秒报错，异常传播到 main 的 except，此时外层 gather future 已处于 done 状态 [E61]。而 Future.cancel() 的行为是：future 已完成或已取消则返回 False，否则才改为取消状态 [E10]。所以 sleepers.cancel() 实际是空操作，未消耗的 7 秒任务继续跑完并打印结果。文档中“取消外层则取消所有子任务”的描述本身没错，前提是外层尚未完成——这正是提问者遗漏的条件 [E16]。所谓“与文档矛盾”并不成立。

第四，正确写法是先显式创建并保存各子任务。ensure_future 可把协程包装为 Task 并返回 [E56] [E59]。在 except 中遍历这些 task 调用 cancel()，再逐个 await 它们以吸收 CancelledError，可参照文档示例中捕获异常后调用 cancel 的模式 [E8]。非致命异常则应在各子协程内部捕获并记录日志，或对可能抛出的部分单独使用 return_exceptions=True，这样不会触发致命分支。

## 冲突与不确定性
目前证据只覆盖 gather 的取消与异常语义、_GatheringFuture 实现关键片段以及 ensure_future 的行为；上传材料中未见到可直接照抄的完整“致命/非致命分流”示例代码，因此方案是依据这些片段组合得出，具体代码细节未获原文逐行印证 [E8] [E56] [E59]。这一实现层面的空白属于未解决项。

## 结论
提问者混淆了“取消正在运行的 gather”与“gather 因异常已完成之后再取消”。在 3.6.8 中，异常一旦传播，外层 future 即告完成，cancel() 只能返回 False [E10] [E46]。要按需求区分异常，应自行持有 task 列表：致命异常时逐个 cancel 并 await 消化取消异常 [E56] [E8]；非致命异常在子任务内记录日志，或用 return_exceptions=True 收集处理 [E1]。整体判断为部分支持：机制解释充分，完整可直接运行的改造代码尚缺原文佐证。

## 引用来源

- [E1] python368&#45;asyncio&#45;task
- [E16] python368&#45;asyncio&#45;task
- [E4] python368&#45;asyncio&#45;task
- [E6] python368&#45;asyncio&#45;task
- [E9] python368&#45;tasks
- [E29] python368&#45;tasks
- [E30] python368&#45;tasks
- [E13] python368&#45;tasks
- [E46] python368&#45;tasks
- [E10] python368&#45;asyncio&#45;task
- [E61] so&#45;59073556
- [E8] python368&#45;asyncio&#45;task
- [E56] python368&#45;tasks
- [E59] python368&#45;tasks