# 为什么删除一行后 pg_table_size 与 pg_total_relation_size 不变

## 研究问题与范围
用户观察到：从表中删除一行后，`pg_table_size` 和 `pg_total_relation_size` 的返回值完全相同，想了解原因。本地材料为一份问答记录 [E1][E2]，并用 PostgreSQL 16 官方文档中 `functions-admin` 与 `routine-vacuuming` 两页作对照。范围为函数语义、MVCC 删除行为、VACUUM 的回收与文件缩小区别。

## 主要发现
- 删除行后 pg_table_size / pg_total_relation_size 是否立即变化：不立即变：DELETE 不立即移除旧行版本，MVCC 需保留；实测删除一行后两函数结果完全不变 [E1] [E21]
- VACUUM 是否回收空间并缩小文件（含全表扫描 vs 索引可用场景）：普通 VACUUM 只把空间标记可重用，通常不还给 OS（仅表尾整页空闲且易得排他锁时例外）；VACUUM FULL 重写文件才最小化 [E18]
- 空间复用（空间被新元组重用）与文件缩小的区别：回收=空间标记为可供新行重用，与文件变小是两回事；日常目标为磁盘占用稳态而非最小尺寸 [E18] [E21]
- pg_table_size 与 pg_total_relation_size 分别测量什么（含索引、TOAST）：pg_table_size=表(不含索引)含 TOAST/FSM/VM；pg_total_relation_size=表+所有索引+TOAST，等价二者之和 [E10] [E13]

## 逐项分析
**1. 行为是否正常。** 这是预期行为，不是 bug。提问者写明"删除一行后，`pg_table_size` 和 `pg_total_relation_size` 保持不变" [E1]，其查询为 `select count(*), pg_table_size('base_statisticvalue'), pg_total_relation_size('base_statisticvalue') ...` [E2]，删除前后结果分别为 11628446,700645376,1223450624 与 11628445,700645376,1223450624 [E5]：行数减一，两个尺寸数字一字未变。

**2. 根本原因在于 MVCC。** 文档明确：在 PostgreSQL 中，对一行的 `UPDATE` 或 `DELETE` 并不会立即移除该行的旧版本；这是多版本并发控制所必需的，因为只要旧版本还可能对其他事务可见就不能删除；最终它占用的空间必须被回收以供新行重用，而这由 `VACUUM` 完成 [E21]。删除只是把元组标记为死元组，数据页和索引页仍占着磁盘，两个函数统计的正是物理文件字节数，所以读数不变。

**3. 即使 VACUUM 之后也未必变小。** 标准 `VACUUM` 会移除表和索引中的死行版本，并把空间标记为可供将来重用，但它不把空间归还操作系统——唯一例外是表末尾的一个或多个页完全空闲且能轻易取得排他表锁 [E18]。此时尺寸函数一般仍返回原值。只有 `VACUUM FULL` 会通过写出一个没有死空间的完整新表文件来主动紧缩，从而把表缩到最小，但耗时长且完成前需要额外磁盘空间 [E18]。

**4. "回收"与"缩小"是两件事。** 常规 vacuum 的目标不是让表保持最小，而是维持磁盘占用的稳态：每个表占用其最小尺寸加上两次 vacuum 之间增长的部分；既然表未来还会增长，频繁执行 `VACUUM FULL` 并不划算，因此对高频更新的表，适度频繁的标准 `VACUUM` 优于稀疏的 `VACUUM FULL` [E19]。此外 autovacuum 守护进程从不发出 `VACUUM FULL` [E19]。

**5. 两个函数量的是文件大小。** `pg_table_size` 计算指定表使用的磁盘空间，排除索引，但包含其 TOAST 表（如有）、空闲空间映射（FSM）和可见性映射（VM） [E13]。`pg_total_relation_size` 计算表的总磁盘空间，包括所有索引和 TOAST 数据，结果等价于 `pg_table_size + pg_indexes_size` [E10]。更底层的 `pg_relation_size` 按 fork（main/fsm/vm/init）给出单个分支大小 [E7]，这也解释了为何 FSM、VM 等辅助文件会一起进入统计。

## 冲突与不确定性
本地材料与两份官方文档在上述各点上一致，未发现相互矛盾之处。需注意，本地记录只呈现了提问者的观察，没有包含回答内容，因此"为什么"的解释完全依据官方文档；另外本地快照未显示该问题的发布时间，故未对其时效性作判断。若要观察尺寸下降，应使用 `VACUUM FULL`（或 `CLUSTER`、表重写类操作），并在删除后另行对比；本次未检索这些替代命令的原文，故不作断言。

## 结论
删除行确实不会改变 `pg_table_size` 与 `pg_total_relation_size` 的结果，因为 `DELETE` 只产生死元组而旧版本因 MVCC 被保留 [E21]，而这两个函数测量的是关系文件（含 TOAST、FSM、VM，后者还含全部索引）的物理字节数 [E13] [E10]。普通 `VACUUM` 只把空间标记为可重用、通常不归还操作系统 [E18]，因此尺寸依旧不变；只有 `VACUUM FULL` 这类重写整个表文件的操作才会真正让读数下降 [E18]。

## 引用来源

- [E1] so&#45;62509238
- [E2] so&#45;62509238
- [E21] 25&#46;1&#46; Routine Vacuuming
- [E18] 25&#46;1&#46; Routine Vacuuming
- [E10] 9&#46;27&#46; System Administration Functions
- [E13] 9&#46;27&#46; System Administration Functions
- [E5] so&#45;62509238
- [E19] 25&#46;1&#46; Routine Vacuuming
- [E7] 9&#46;27&#46; System Administration Functions