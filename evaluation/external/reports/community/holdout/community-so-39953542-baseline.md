# Redis 中 AOF 与 RDB 备份对比

## 研究问题与范围

本报告针对用户提供的 Redis 官方持久化文档（redis.io persistence 页面）及一份本地 Stack Overflow 提问，回答 AOF 与 RDB 两种持久化/备份机制的原理、优缺点、关键配置、备份方式与恢复顺序。官方文档为权威依据 [E9]，本地文档仅反映使用者的实际困惑（如 60 秒数据容忍度、`save 60 10000` 触发频率），不作为技术结论来源 [E3][E5]。

## 主要发现

- 本地文档中关于 Redis AOF/RDB 持久化的内容是什么？：本地文档仅为 Stack Overflow 提问，提到 AOF+RDB 合用、appendfsync everysec、save 60 10000；非权威资料 [E1][E3]
- RDB 快照的机制、优缺点与关键配置是什么？：RDB 是紧凑单文件时间点快照，适合备份与灾难恢复、重启快；但可能丢数分钟数据，fork 可能造成毫秒至秒级卡顿 [E22][E9]
- AOF 的写入、重写与 fsync 策略是什么？：AOF 默认 everysec 仅丢约 1 秒写入；always 慢但支持组提交，no 由内核决定；AOF 文件更大、可能更慢 [E6][E7][E35]
- 两者如何配合、官方备份建议与恢复流程是什么？：两者同时启用时优先用 AOF 恢复；AOF 备份需暂停重写；Redis 8.10 起可用 BACKUP 命令族在线备份 [E21][E31][E40]

## 逐项分析

RDB 是紧凑的单文件时间点快照，适合归档备份与灾难恢复，父进程只 fork 子进程、不直接做磁盘 I/O，大数据集下重启比 AOF 更快 [E22]。其缺点是快照间隔通常为五分钟以上，异常停机可能丢失最后数分钟数据；而且因数据集大时 fork 可能耗时，造成毫秒甚至约一秒的停顿 [E9]。RDB 文件一旦生成就不再修改，生成时用临时名并原子改名，因此运行时可直接复制 [E27]；官方建议用 cron 每小时、每日做快照并每日转移到数据中心之外 [E29]。

AOF 通过记录写命令获得更高持久性：默认每秒 fsync，最多丢约一秒写入 [E11]；always 每次 fsync、很慢但支持组提交，no 交给内核（Linux 通常约 30 秒刷盘）[E6][E7]。AOF 是追加日志、无寻址问题，尾部半截命令可用 redis-check-aof 修复，文件过大时可在后台安全重写 [E11]；代价是文件通常比 RDB 大，某些 fsync 策略下更慢 [E35]。

两者同时启用时，重启优先用 AOF 重建数据，因为它最完整 [E21]。备份 RDB 时可安全在线复制 [E27]；备份 AOF（7.0 起多文件存放于 `appenddirname`）需先关闭自动重写并确认无重写进行中，才可复制目录，或改用硬链接缩短停写窗口 [E31][E32][E33]。Redis 8.10.0 起 `BACKUP` 命令族可产生免停写、自包含的 BASE+INCR+manifest 备份 [E40]。

## 冲突与不确定性

本地文档只是使用者的提问，其“是否启用 AOF”的判断是其个人容忍 60 秒数据丢失的偏好 [E3]，与官方建议的 everysec 秒级持久性并不冲突，但也不能作为配置依据。本次未发现官方文档内部相互矛盾的陈述；备份流程细节（多文件 AOF、BACKUP 命令族）有版本前提（7.0.0、8.10.0），对旧版本需按旧流程处理 [E38][E40]。

## 结论

对备份与灾难恢复，优先保留 RDB 快照并按计划异地转存 [E22][E29]；若要求秒级数据安全，则启用 AOF 的默认 everysec 策略 [E11]。两者可并存，恢复时以 AOF 为准 [E21]。AOF 备份须避开重写窗口，新版本可考虑 `BACKUP` 命令族实现在线一致备份 [E32][E40]。

## 引用来源

- [E9] Redis persistence
- [E3] so&#45;39953542
- [E5] so&#45;39953542
- [E1] so&#45;39953542
- [E22] Redis persistence
- [E6] Redis persistence
- [E7] Redis persistence
- [E35] Redis persistence
- [E21] Redis persistence
- [E31] Redis persistence
- [E40] Redis persistence
- [E27] Redis persistence
- [E29] Redis persistence
- [E11] Redis persistence
- [E32] Redis persistence
- [E33] Redis persistence
- [E38] Redis persistence