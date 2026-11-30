# 为什么删除一行后 pg_table_size 与 pg_total_relation_size 不变

## 研究问题与范围
针对本地材料中“删除一行后 `pg_table_size` 和 `pg_total_relation_size` 结果没有变化”的疑问，结合 PostgreSQL 16 官方文档，说明这两个函数统计的是什么、DELETE 在 MVCC 下的物理行为，以及何时表文件才会真正变小。范围限于本地材料与 postgresql.org/docs/16 两份文档。

## 主要发现
- 本地材料中用户观察到的现象与数据是什么？：删前25661到11628446行，pg_table_size=700645376、pg_total_relation_size=1223450624 均未变 [E1][E2][E5]
- pg_table_size / pg_total_relation_size 的定义是什么？：二者统计磁盘空间；pg_total_relation_size=pg_table_size+pg_indexes_size [E21][E17]
- DELETE 后空间为何未立即归还（死元组与段文件保留）？：UPDATE/DELETE 不立即移除旧行版本，空间需 VACUUM 回收复用 [E10]
- VACUUM 与 VACUUM FULL 对表文件大小的不同影响？：普通 VACUUM 仅标记可复用，通常不归还操作系统；VACUUM FULL 重写表 [E11][E7][E9]

## 逐项分析
**现象确认。** 提问者用 `select count(*), pg_table_size(...), pg_total_relation_size(...)` 观察表大小，删除一行后行数从 11628446 降到 11628445，而两个大小值 700645376 与 1223450624 完全不变 [E1][E5]。

**函数语义。** `pg_table_size` 计算指定表占用的磁盘空间，不含索引，但包含其 TOAST 表、空闲空间映射和可见性映射 [E21]；`pg_total_relation_size` 计算包含全部索引和 TOAST 数据的总磁盘空间，等价于 `pg_table_size + pg_indexes_size` [E17]。二者测量的都是“磁盘文件占用”，而不是活元组数量或逻辑数据量。

**MVCC 与死元组。** PostgreSQL 中 UPDATE 或 DELETE 一行并不会立即移除旧行版本，这是 MVCC 所需的，因为旧版本在其他事务看来可能仍然可见；之后由 VACUUM 回收其空间供新行复用 [E10]。因此删除一行只是把该元组标记为死元组，数据页文件并不会因一条记录而缩短，函数返回值不变是预期行为。

**何时才会变小。** 标准 VACUUM 删除死行版本并标记空间可复用，但除了表尾整页空闲且能取得排他锁的特殊情况外，不会把空间归还操作系统；`VACUUM FULL` 则通过写入完整的新表文件来压缩表、消除死空间，从而最小化表大小，但耗时长且需要额外磁盘空间 [E11]。文档还指出，若频繁大量删除后需回收多余磁盘空间，应使用 `VACUUM FULL`、`CLUSTER` 或表重写类 `ALTER TABLE`，它们要求 ACCESS EXCLUSIVE 锁 [E7]。若表内容会被周期性全部清空，用 `TRUNCATE` 比 DELETE 加 VACUUM 更直接，可立即回收空间 [E9]。

**实践含义。** 想度量“一行或一次查询占多少空间”，不应依赖删除前后这一差值；可考虑 `pg_total_relation_size` 差值配合统计信息，或对测试副本做 `VACUUM FULL` 后再比较。日常运行 autovacuum 的目标是维持稳态空间复用而非让表缩到最小 [E12]。

## 冲突与不确定性
本地材料与官方文档之间没有冲突。仍有一点不确定：用户环境当时是否已运行过 VACUUM、以及具体版本与是否 autovacuum 开启，材料中未说明；但这不影响核心结论——即使运行普通 VACUUM，表文件通常也不缩小 [E11]。

## 结论
该现象不是测量错误，而是 PostgreSQL MVCC 与文件级空间管理的正常表现：DELETE 只留下死元组，`pg_table_size` 和 `pg_total_relation_size` 统计的是磁盘文件占用，因此在 VACUUM FULL（或 CLUSTER、表重写）之前不会因删除少量行而变化 [E10][E11][E21][E17]。

## 引用来源

- [E1] so&#45;62509238
- [E2] so&#45;62509238
- [E5] so&#45;62509238
- [E21] 9&#46;27&#46; System Administration Functions
- [E17] 9&#46;27&#46; System Administration Functions
- [E10] 25&#46;1&#46; Routine Vacuuming
- [E11] 25&#46;1&#46; Routine Vacuuming
- [E7] 25&#46;1&#46; Routine Vacuuming
- [E9] 25&#46;1&#46; Routine Vacuuming
- [E12] 25&#46;1&#46; Routine Vacuuming