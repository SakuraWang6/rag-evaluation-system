# 慢审批与整批取消的合成验收

10 个同键审批请求等待远端核验时，进度读取返回 HTTP 200。对 3,600 个排队作业整批取消时，研究级聚合从 7,201 次降到 2 次。这两项测量各有独立夹具，不能据此推断生产吞吐量或上游请求的停止时间。

## 环境和范围

2026-12-24 在同一台 macOS 27.2.1 arm64 主机上比较 `f3b4606` 与 [审批改动](https://github.com/SakuraWang6/rag-evaluation-system/commit/b9233c6) 和 [批量取消改动](https://github.com/SakuraWang6/rag-evaluation-system/commit/ea1e97e)。使用 Zulu Java 21.0.13.1、Maven Wrapper 3.9.9、Spring Boot 3.4.13、Testcontainers 1.21.4、PostgreSQL 18.6 和 Redis 8。测试数据库使用容器默认的 `fsync=off`。仅使用合成计划和模拟的 Python 核验，关闭分派。请求实际经过 HTTP、角色校验、事务、数据库和审计。正式研究保持[封存](HOLDOUT.md)。

## 同键重试期间能否读取进度

单域一名合成成员，三个研究组。第一条审批停在 `resolveBatch`，其余九条用同一主体、请求正文和幂等键跟进。读取研究所有者的进度，计时从发出 GET 到收到响应。连接数在池满或等待约 3 秒后采样。放行审批后复读进度。

| 版本 | 等待期间活跃连接 / 池上限 | 进度 HTTP，等待前 / 中 / 后 | 等待期间 GET 耗时，毫秒 | 进度读取审计 | 审批 / 执行授权 |
| --- | --- | --- | --- | --- | --- |
| 基线 | 10 / 10 | 200 / 503 / 200 | 5,048 | 2 / 3 | 1 / 1 |
| 修复后 | 0 / 10 | 200 / 200 / 200 | 12、14、6（三次独立复验） | 3 / 3 | 1 / 1 |

[GrantServiceTest](../../control-plane/src/test/java/io/rageval/controlplane/GrantServiceTest.java) 还在 500 毫秒内每 10 毫秒检查活跃连接数，本轮峰值为 0。远端核验没有绑定数据库连接。一次审批成功、九次重放，仅占用三个研究组各自的槽位。并发驳回、到期、远端取消、超时与同键重试均重新判断授权。注入审计写入失败时返回 503，事务回滚，日志只留下可追踪的失败信号。

## 批量取消的成本

单域分别登记 24、120、480、1,200 名合成成员，A/B/C 三组，每个作业 5 题、2 轮。所有者登记并由独立审批人批准。每轮按四档顺序启动后取消，轮间重建测试状态。每档重复三次，以单次 HTTP 调用的墙钟时间计量，不含登记与审批。启动均返回 202，取消均返回 200 和 `STOPPED`。

| 排队作业 | 题次 | 启动中位数，基线 → 修复后（毫秒） | 基线取消三次（毫秒） | 修复后取消三次（毫秒） | 取消中位数，基线 → 修复后（毫秒） | 研究聚合次数，基线 → 修复后 |
| ---: | ---: | ---: | --- | --- | ---: | ---: |
| 72 | 720 | 26 → 24 | 183、103、92 | 22、10、11 | 103 → 11 | 145 → 2 |
| 360 | 3,600 | 86 → 84 | 781、634、639 | 40、28、27 | 639 → 28 | 721 → 2 |
| 1,440 | 14,400 | 319 → 305 | 4,532、5,424、4,948 | 105、90、95 | 4,948 → 95 | 2,881 → 2 |
| 3,600 | 36,000 | 856 → 841 | 23,939、26,371、22,159 | 266、237、244 | 23,939 → 244 | 7,201 → 2 |

另用 [StudyCancellationIT](../../control-plane/src/test/java/io/rageval/controlplane/StudyCancellationIT.java) 对隔离数据库开启 `pg_stat_statements`。每次取消前重置统计，响应后累计含 `study_progress` 或 `sum(completed)` 的语句调用，排除统计查询本身。此列只计研究聚合。基线每档一次，修复后四档各三次均为 2 次，分别用于写入批量终态事件与进度游标、读取所有者回执。逐作业事件和审计仍各有一条。

[StudyLifecycleTest](../../control-plane/src/test/java/io/rageval/controlplane/StudyLifecycleTest.java) 单独覆盖混合状态、已消耗额度、停止后复核、并发幂等和事件失败回滚。[ProgressStreamTest](../../control-plane/src/test/java/io/rageval/controlplane/ProgressStreamTest.java) 对照停止响应与 SSE 终态，终态游标重连返回 204。表内未测在途模型请求，也未覆盖 120,000 题次的整批取消。

## 复跑

从仓库根目录使用 Java 21、Docker 和项目的 Python 测试环境。计时只用于观察，自动验收检查状态、事件、审计、池占用与聚合次数。

```sh
./mvnw -f control-plane/pom.xml \
  -Dtest=GrantServiceTest,StudyCancellationIT,StudyLifecycleTest,ProgressStreamTest test
```
