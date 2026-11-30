# Redis 中 AOF 与 RDB 备份机制对比

## 研究问题与范围
本报告基于用户指定来源（redis.io 持久化官方文档）与本地材料，比较 RDB 与 AOF 两种持久化/备份方式：各自的作用与触发方式、破坏性故障下的数据损失窗口、如何取舍、能否同时启用，以及重启时的恢复优先级。

## 主要发现
- RDB 快照的作用、触发方式(save 指令)与数据损失窗口：RDB为定时点快照，由save规则或SAVE/BGSAVE触发；崩溃可能丢失数分钟数据 [E44] [E17] [E9] [E15]
- AOF 的工作方式、fsync 策略(everysec 等)与数据损失窗口：AOF记录每次写命令并在启动时重放；默认everysec，约丢1秒数据 [E25] [E6] [E7] [E11]
- 两者如何取舍、可否同时启用及恢复/重启影响：可同时启用(RDB+AOF)；重启时优先用更完整的AOF重建数据 [E25] [E48] [E39] [E40] [E41]

## 逐项分析

**RDB**：RDB 是紧凑的单文件时间点快照，适合备份、灾难恢复，且重启更快 [E15]。默认写入 `dump.rdb`，可通过 `save N M` 规则或手动 `SAVE`/`BGSAVE` 触发 [E44]；例如 `save 60 1000` 表示 60 秒内至少 1000 次改动则落盘 [E17]。其缺点是快照通常每五分钟或更久一次，非正常停机可能丢失最近数分钟数据，且大数据集上 `fork()` 可能造成毫秒级甚至约一秒的停顿 [E9]。

**AOF**：AOF 记录每条写操作，启动时重放以重建数据集 [E25]。fsync 策略有三种：`always`（每次追加都 fsync，最安全但极慢）、`everysec`（推荐默认，灾难时约丢 1 秒）、`no`（交给操作系统，Linux 通常约 30 秒刷一次）[E6]；默认每秒 fsync 兼顾速度与安全 [E7]，且 fsync 用后台线程执行，最多丢失约一秒写入 [E11]。代价是 AOF 文件通常更大，且在极端写负载下 RDB 的延迟保障更好 [E21]。

**取舍与共存**：文档明确指出若想获得接近 PostgreSQL 的数据安全度，应同时使用两种方式 [E39]；若可接受灾难时丢失几分钟数据，可只用 RDB [E40]；不推荐只用 AOF，因为定期 RDB 快照对备份、快速重启及应对 AOF 引擎缺陷都很有价值 [E41]。可同时启用（RDB + AOF）[E25]；两者同时启用时重启会优先用 AOF 重建，因其最完整 [E48]。

## 冲突与不确定性
本次运行未发现来源间实质冲突。用户配置 `save 60 10000` 是否意味“每 60 秒一次备份”属源材料的引申提问 [E5]，官方文档说明该规则仅在有足够改动时才触发 [E17]，实际间隔可能更长，需注意区别。逐秒 fsync 在主机层面仍非绝对零丢失。

## 结论
RDB 适合低成本、单文件、便于异地归档的定时备份，但损失窗口为数分钟；AOF（默认 everysec）把损失窗口压到约 1 秒，文件更大。对于“不能丢太多数据”的场景，推荐 RDB + AOF 双开：AOF 保实时性，RDB 提供干净的快照备份与更快的重启恢复 [E39] [E48] [E15]。

## 引用来源

- [E44] Redis persistence
- [E17] Redis persistence
- [E9] Redis persistence
- [E15] Redis persistence
- [E25] Redis persistence
- [E6] Redis persistence
- [E7] Redis persistence
- [E11] Redis persistence
- [E48] Redis persistence
- [E39] Redis persistence
- [E40] Redis persistence
- [E41] Redis persistence
- [E21] Redis persistence
- [E5] so&#45;39953542