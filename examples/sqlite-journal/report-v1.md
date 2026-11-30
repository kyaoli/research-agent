# 调研工作台：本地盘选用 WAL，NAS 双机方案须改为客户端/服务器

## 研究问题与范围
用户在 Linux 主机的本地盘运行调研工作台，工作台会写入任务事件，同时有人执行长时间报表导出；需要结合上传的双连接实验和 SQLite 官方资料，判断应选用 DELETE 回滚日志还是 WAL，并改写“两台主机直接打开 NAS 上同一数据库文件”的方案，同时说明读写并发、检查点代价和实测边界。范围仅限上传的文档和 sqlite.org 官方页面，NAS 具体替代配置属于剩余空白。

## 主要发现
- 上传实验文档记录了什么双连接并发测试结果（读写阻塞、错误、耗时）？：DELETE 下写提交遇 SQLITE_BUSY，WAL 下提交成功且长读仍读到旧值；未测吞吐延迟。 [E4] [E6] [E7] [E5]
- SQLite 官方对 WAL 与 DELETE 回滚日志读写并发差异的说明是什么？：WAL 读写互不阻塞可并发；仅允许单一写者，回滚日志需删除日志文件才算提交。 [E8] [E20] [E14] [E18]
- WAL 检查点的代价与触发机制、以及长读事务对 WAL 文件增长的影响？：检查点需同步与寻道故慢于写事务；长读事务阻止检查点推进，导致 WAL 变大与读变慢。 [E38] [E32] [E33] [E37] [E46] [E39]
- 官方对网络文件系统/NAS 上使用 WAL 的立场与替代方案？：WAL 依赖共享内存的 wal-index，所有进程须同一主机，不能用于网络文件系统。 [E10] [E30] [E35]
- 官方对多写者及大事务规模下的引擎选择建议是什么？：多线程多进程同时写应选客户端/服务器数据库；SQLite 每库仅一写者但可排队。 [E16] [E17] [E18] [E27]

## 逐项分析
本地盘场景：实验使用 SQLite 3.45.1、同一主机本地临时文件、两个连接、锁等待超时为零，并且读到的事务保持打开 [E4]。在 DELETE 模式下，写连接提交时遇到 SQLITE_BUSY；释放读锁后写才成功，而在 WAL 模式下同一操作提交成功 [E6] [E7]。官方说明 WAL 下读者与写者互不阻塞、可以并发 [E8]，而回滚日志需删除日志文件才算提交 [E14]；WAL 只有单一写者 [E18]。因此“事件写入 + 长时间导出”应选用 WAL。

检查点代价：WAL 多出一个检查点原语 [E20]，检查点需要 fsync 和更多寻道，因此整体慢于普通写事务 [E38]；默认在 WAL 达到约 1000 页时由提交线程触发自动检查点，导致偶发提交明显变慢 [E46]，长期运行时会重复执行直到回退 WAL [E39]。长读事务会让检查点停在读者 end mark 处 [E32]，进而使 WAL 不断变大，而读性能会随 WAL 体积下降 [E37]。实验中也观察到读事务未结束前被动检查点写回 0 帧，结束后写回 1 帧 [E5]。

NAS 方案：WAL 要求所有进程在同一台主机上，因为它依赖共享内存，不能在网络文件系统上工作 [E10]；wal-index 位于共享内存，这正是不支持网络文件系统的原因 [E30] [E35]。官方建议：对于多线程或多进程需要同时写入的情况，应使用客户端/服务器数据库 [E16] [E17]；SQLite 每库只能有一个写者，但通常可以排队轮流写 [E18]，该页面更新于 2025-05-31 [E28]。

## 冲突与不确定性
- 实验只覆盖本地临时文件、锁超时为 0、单帧日志，未测试吞吐和延迟，也未测试多机文件系统，因此 NAS 上的行为没有任何实测支撑 [E4] [E5]。
- 关于 NAS 多主机的替代配置（如何架设服务器、是否用 rollback journal 绕过），官方所查页面未给出具体做法；这是一处未解决的空白，只能依据 whentouse 的客户端/服务器建议推断 [E16] [E27]。

## 结论
本地盘应切换为 WAL：`PRAGMA journal_mode=WAL;`，以缓解导出时的读写阻塞。部署时建议将报表查询与事件写入放在同一主机的不同连接上，并关注检查点：可将长导出拆分为短事务，或设置较低的读快照时长，避免 WAL 无限增长。两台主机直接打开 NAS 上同一文件的方案应放弃；改为由一台主机运行服务进程统一访问数据库，另一台通过该服务读写，或迁移到客户端/服务器数据库。

## 引用来源

- [E4] observations
- [E6] observations
- [E7] observations
- [E5] observations
- [E8] Write&#45;Ahead Logging
- [E20] Write&#45;Ahead Logging
- [E14] Write&#45;Ahead Logging
- [E18] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better
- [E38] Write&#45;Ahead Logging
- [E32] Write&#45;Ahead Logging
- [E33] Write&#45;Ahead Logging
- [E37] Write&#45;Ahead Logging
- [E46] Write&#45;Ahead Logging
- [E39] Write&#45;Ahead Logging
- [E10] Write&#45;Ahead Logging
- [E30] Write&#45;Ahead Logging
- [E35] Write&#45;Ahead Logging
- [E16] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better
- [E17] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better
- [E27] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better
- [E28] 2&#46; Situations Where A Client&#47;Server RDBMS May Work Better