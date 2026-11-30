# 如何在 gather 中一个任务失败时取消其余任务

## 研究问题与范围
用户想知道：用 `asyncio.gather` 并发运行多个任务时，若其中一个任务失败，如何取消其余仍在运行的任务。依据为 3.11 官方文档两页（协程与任务、Future），并检查了当前提供的本地文档；本报告只依据本次抓取到的原文。

## 主要发现
- 本地文档是否涉及 asyncio.gather 与任务取消：本地文档是一篇 Stack Overflow 提问，指出 gather 中一个任务抛异常时其他任务仍继续，并问如何取消剩余任务 [E5] [E1]
- gather(return_exceptions) 对首个异常与其他任务的影响：3.11 文档明确：return_exceptions=False 时首个异常立即传播，其他 awaitable 不被取消、继续运行 [E8]
- 如何在一个任务失败时取消其余任务（官方推荐做法）：官方推荐改用 TaskGroup：任一任务失败即取消组内剩余任务，最后抛出 ExceptionGroup [E9] [E11] [E12]

## 逐项分析
**1. 现象与本地材料。** 你贴的本地文档是一个 Stack Overflow 提问，提问者说“当 gather 中一个任务抛出异常时，其他任务仍被允许继续运行”，并追问“如何取消剩余任务”，还提到直接对 gather 调用 cancel 似乎并不会取消它 [E5] [E1] [E3]。这与官方文档描述的行为一致，但本地材料本身只提出问题，没有给出权威解法 [E1]。

**2. gather 的真实行为。** 3.11 文档对 `gather()` 的说明是：当 `return_exceptions` 为 False（默认值）时，第一个抛出的异常会立即传播给 await `gather()` 的任务，而 `aws` 序列中的其他 awaitable 不会被取消，会继续运行；当 `return_exceptions` 为 True 时，异常被当作成功结果处理，汇总进结果列表 [E8]。另外，如果是 `gather()` 本身被取消，那么所有尚未完成的 awaitable 也会被取消；反之，若 `aws` 中某个 Task/Future 被取消，则只当作它抛出了 `CancelledError`，`gather()` 不会被取消，文档明确说这是为了防止单个任务的取消波及他人 [E8]。所以「一个失败就全停」并不是 gather 的默认语义，也不是 return_exceptions 能切换出来的语义。

**3. 官方推荐方案：TaskGroup。** 文档明确指出，创建并并发运行任务、等待其完成的更现代方式是 `asyncio.TaskGroup`（3.11 新增）[E9]。TaskGroup 的语义正好符合你的需求：组内任一任务以非 `asyncio.CancelledError` 的异常失败时，组内剩余任务会被取消，此后不能再向组中添加任务；若此时 `async with` 语句体仍在执行，则包含该语句的任务也会被取消，但这个 `CancelledError` 不会冒出 `async with` [E11]。所有任务结束后，若有任务以非 `CancelledError` 异常失败，这些异常会被合并成一个 `ExceptionGroup`（或 `BaseExceptionGroup`）抛出 [E12]。若任务是 `KeyboardInterrupt` 或 `SystemExit`，组仍会取消剩余任务并等待它们，然后重新抛出原始异常而非异常组 [E13]。

**4. 仍要用 gather 时的做法。** 文档没有在 gather 一节给出「失败即取消其余」的现成参数 [E8]；要保留 gather，只能自己保存任务列表，捕获首个异常后再逐个取消未完成任务并等待其结束——这属于根据上述语义推导的写法，官方 3.11 文档并未直接示范。

## 冲突与不确定性
本地材料与官方文档在「其他任务是否继续」这一点上并不冲突：提问者的描述 [E5] 与文档一致 [E8]；但本地材料对「对 gather 调 cancel 无效」的感受 [E3] 需要按文档区分对象——取消 gather 本身会取消未完成的子 awaitable，而取消某个子任务不会连带取消 gather [E8]。不确定之处是：官方文档未提供 gather 版的「失败即取消」代码示例，上述第 4 点的手写方案仅为语义推导。

## 结论
`gather` 默认不会因为一个任务失败而取消其他任务，`return_exceptions=True` 只是把异常当作结果收集，同样不会取消 [E8]。若目标是「一个失败，其余全停」，最直接的做法是按官方建议改用 `asyncio.TaskGroup`，它会自动取消剩余任务并以 `ExceptionGroup` 汇总错误 [E9] [E11] [E12]。若必须留在 `gather`，就需自行记录任务、在捕获首个异常后取消并等待未完成的任务。

## 引用来源

- [E5] so&#45;59073556
- [E1] so&#45;59073556
- [E8] Coroutines and Tasks
- [E9] Coroutines and Tasks
- [E11] Coroutines and Tasks
- [E12] Coroutines and Tasks
- [E3] so&#45;59073556
- [E13] Coroutines and Tasks