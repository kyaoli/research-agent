# SQLite 日志模式选择与 NAS 共享部署评估

## 研究问题与范围
目标是为 Linux 单机上的调研工作台选择回滚日志（DELETE）还是 WAL，并评估两台主机直接打开 NAS 上同一数据库文件的可行性。依据包括上传的双连接实验记录 [E5] 与 SQLite 官方 WAL 文档、适用场景文档 [E8][E16]。实验仅覆盖同机本地文件的两个连接，未测吞吐、延迟与多机行为 [E5]。

## 主要发现
- 上传的双连接实验测了什么、得出什么结论？：本地单机、两连接、锁超时0：DELETE 下长读事务使写提交得 SQLITE_BUSY，WAL 下同一情形写提交成功且读方仍见旧值；仅记录事务结果与检查点计数。 [E5][E6][E7]
- 读写并发：WAL 与 DELETE 日志在读多写少场景下差别如何？：官方称 WAL 读写互不阻塞、多数场景更快；但仍可能在独占锁、关闭清理、崩溃恢复时出现 SQLITE_BUSY。 [E8][E24][E26][E28]
- WAL 检查点的代价与触发机制是什么？：提交使 WAL 达 1000 页或最后连接关闭时自动 PASSIVE 检查点；有读者时可能无法完成，本次实测读事务期间写回 0 帧。 [E38][E40][E1]
- 网络文件系统（NAS）场景官方立场如何，两台主机共享需怎么改？：WAL 不适用于网络文件系统；官方建议多机经网络直访同一库时改用客户端/服务器数据库。 [E10][E16][E17]

## 逐项分析
本机场景：DELETE 模式下长读事务会阻塞写提交，实验中写方首次提交返回 SQLITE_BUSY [E6]；WAL 下同一情形提交成功，读方仍读到旧值 0，形成快照隔离 [E7]。官方也确认 WAL 读不阻塞写、写不阻塞读，且多数场景更快 [E8]。这与“写事件 + 长时间导出报表”的负载契合，故本地盘应切到 WAL：`PRAGMA journal_mode=WAL;` [E35]。

但 WAL 并非零 BUSY：独占锁、最后连接关闭清理、崩溃恢复期间查询仍可能返回 SQLITE_BUSY [E24][E26][E27][E28]，应用需重试。

检查点方面，默认在 WAL 达 1000 页的提交或最后连接关闭时触发 PASSIVE 检查点 [E38]；PASSIVE 不干扰其他连接，有并发读者时可能无法跑完 [E40]。本次实测佐证：读事务持有期间 1 帧、写回 0 帧，读结束后再跑写回 1 帧 [E1]。官方还指出读性能与写性能在检查点频率上存在取舍 [E33]，长导出期间 WAL 可能持续增长。

NAS 场景：官方明确 WAL 要求所有进程在同一主机，不能用于网络文件系统，因需共享内存 wal-index [E10]；直访网络库还面临锁实现缺陷与性能问题，官方建议多客户端经网络访问同一库时改用客户端/服务器数据库 [E16]，并避免多机同时直访 [E17]。

## 冲突与不确定性
本地实验未测吞吐、延迟与多机/NAS 行为 [E5]，本次未实测 FULL/RESTART 检查点阻塞时长，因此 NAS 方案的性能影响属推断而非实测。两台主机方案应改为单机应用服务器持有 SQLite（WAL）或迁移到客户端/服务器数据库 [E16][E17]；若确需保留 SQLite，至少不得让两机直接打开同一网络文件 [E10]。

## 结论
单机本地盘：采用 WAL，配合重试处理残余 BUSY 并监控 WAL 大小/检查点。两台主机：放弃 NAS 直开方案，改为“单应用服务器 + WAL”或改用客户端/服务器数据库；相关代价未经多机实测，需在上线前补充验证。

## 引用来源

- [E5] observations
- [E8] Write&#45;Ahead Logging
- [E16] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better
- [E6] observations
- [E7] observations
- [E24] Write&#45;Ahead Logging
- [E26] Write&#45;Ahead Logging
- [E28] Write&#45;Ahead Logging
- [E38] Write&#45;Ahead Logging
- [E40] Write&#45;Ahead Logging
- [E1] observations
- [E10] Write&#45;Ahead Logging
- [E17] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better
- [E35] Write&#45;Ahead Logging
- [E27] Write&#45;Ahead Logging
- [E33] Write&#45;Ahead Logging