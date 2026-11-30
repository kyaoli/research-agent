# asyncio.gather 中一个任务失败时如何取消其余任务

## 研究问题与范围
问题来自本地材料中的 StackOverflow 提问：调用方希望区分“致命错误”（应取消全部剩余任务）与“非致命错误”（记录日志后让其他任务继续）[E5]。提问者用 `gather(...)` 加 `except` 里 `sleepers.cancel()` 实现，却发现 7 秒的睡眠仍然跑完（输出含“Slept for 7secs.”）[E18][E21]。范围限于 Python 3.11 官方 `asyncio-task` 与 `asyncio-future` 文档，加上该本地材料。

## 主要发现
- asyncio.gather 默认在某个任务抛异常时如何处理其余任务？：默认 return_exceptions=False 时首个异常立即抛给等待方，其余 awaitable 不被取消并继续运行 [E12][E2]
- gather 返回的聚合 Future 上调用 cancel() 是否取消子任务？：gather 传播异常后已标记 done，此时再调 gather.cancel() 不会取消任何子任务 [E6][E4][E21]
- 推荐做法：return_exceptions 或手动取消其余任务的代码模式？：需自己持有 task 列表逐个 cancel，或改用 TaskGroup 自动取消剩余任务 [E12][E10][E29]

## 逐项分析
**1. gather 的默认语义。** 文档明确：`return_exceptions` 为 False（默认）时，第一个被抛出的异常会立即传播给等待 `gather()` 的任务，而 `aws` 序列中其他 awaitable “不会被取消并会继续运行”[E12]。这与本地材料的陈述一致[E2]。

**2. 为什么 `gather.cancel()` 无效。** 关键在时序：当 `gather()` 把异常传播给调用者时，它自身已被标记为完成（done）[E6]。而 `Future.cancel()` 在 Future 已完成或已取消时只返回 False、不做任何事[E10]。因此 `except` 块中再调用 `sleepers.cancel()` 为时已晚，一个子任务都不会被取消[E6]。doc 还补充：`gather()` 本身被取消时才会取消所有未完成的子任务（3.7 起不受 `return_exceptions` 影响）[E12][E6]。本地材料中的“取消无效”现象正符合此解释[E4][E21]。

**3. 可行做法。** 方案一：先自行创建任务并保留引用，再 `gather(*tasks)`；出错时遍历 `tasks` 对每个未完成的调用 `cancel()`（可配合 `await gather(*tasks, return_exceptions=True)` 收尾）。文档给出的保证是：由 `gather()` 取消时，未完成者会被取消[E12]，而对单个 Future 调 `cancel()` 会把其状态置为 cancelled 并调度回调[E10]。方案二（3.11 推荐）：改用 `asyncio.TaskGroup`，文档称它是创建并并发运行任务的“更现代方式”[E13]；组内首个非 `CancelledError` 异常会使剩余任务被取消，最终失败异常合并为 `ExceptionGroup` 抛出[E29][E30]。注意 `return_exceptions=True` 只是把异常当作结果收集、不会取消其余任务[E12]，不适合“致命错误即全部取消”的需求。

## 冲突与不确定性
本地材料抱怨该行为“与文档矛盾”[E22]，但它引用的是 3.6 版签名[E23]；3.11 文档已明说异常传播后 `gather.cancel()` 不取消任何子任务[E6]，二者并不真正冲突，属版本/时序误解。未确定项：本地文档没有显示任何回答，故无法核对社区给出的具体代码；另外 3.11 文档未给出逐个 cancel 的完整示例，上述方案一是依据文档语义推导，未及运行验证。

## 结论
不要指望在捕获异常后再取消 `gather` 的聚合 Future——它已 done，`cancel()` 直接返回 False[E6][E10]。要“一个失败即全取消”，要么保留 task 引用并逐个 `cancel()`[E12][E10]，要么在 3.11 上直接用 `TaskGroup`，由它自动取消剩余任务并以 `ExceptionGroup` 汇报[E29][E30]。若只想区分致命/非致命错误，可在任务内部把非致命异常捕获记录，致命异常照常抛出。

## 引用来源

- [E5] so&#45;59073556
- [E18] so&#45;59073556
- [E21] so&#45;59073556
- [E12] Coroutines and Tasks
- [E2] so&#45;59073556
- [E6] Coroutines and Tasks
- [E4] so&#45;59073556
- [E10] Futures
- [E29] Coroutines and Tasks
- [E13] Coroutines and Tasks
- [E30] Coroutines and Tasks
- [E22] so&#45;59073556
- [E23] so&#45;59073556